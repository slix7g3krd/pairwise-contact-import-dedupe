"""通讯录批量导入：统一号码、快照分页、指纹去重、授权范围、多字段合并、逐条回滚。

本模块的所有公开入口都是"容错"的：即使传入的数据形状不对，也返回一个可用的
结果（通常是空集合 / 带状态说明的字典），而不是抛出与业务无关的异常。真正需要
拒绝的数据由 :func:`validate_contactimport` 和 :func:`cid_rollback` 报告。

设计要点：
- 号码：输出 E.164 形式（``+8613800138000``），带不带国家码都会归一。
- 分页：游标里带首次读取时的快照键，导入期间新增联系人不会让后续记录错位。
- 写入：以内容指纹去重，重启/重放时已写入的记录会被跳过。
- 范围：只遍历系统授权的联系人集合，不再拿授权值去索引全量列表。
- 合并：必须名称 + 号码（或名称 + 邮箱）至少两个字段一致才合并。
- 失败：逐条事务；单条失败只回滚该条，其它已写入记录保留。
"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import unicodedata
import zlib
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------

_COUNTRY_CODE = {
    "CN": "86",
    "US": "1",
    "CA": "1",
    "GB": "44",
    "HK": "852",
    "MO": "853",
    "TW": "886",
    "JP": "81",
    "KR": "82",
    "SG": "65",
    "MY": "60",
    "TH": "66",
    "IN": "91",
    "DE": "49",
    "FR": "33",
    "IT": "39",
    "ES": "34",
    "RU": "7",
    "BR": "55",
    "AU": "61",
    "NZ": "64",
}

_PHONE_FIELDS = ("phone", "number", "tel", "telephone", "mobile", "phone_number", "phoneNumber")
_NAME_FIELDS = ("name", "display_name", "full_name", "displayName", "fullName")
_EMAIL_FIELDS = ("email", "mail", "emailAddress")
_ID_FIELDS = ("id", "contact_id", "contactId", "uid", "key")

_CN_MOBILE_PREFIX = "1"


def _as_text(value: Any) -> str:
    """把任意值转成可比较的文本；None / 缺失统一为空串。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple)):
        return ",".join(_as_text(v) for v in value)
    if isinstance(value, Mapping):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return str(value)


def _fold(value: Any) -> str:
    """名称/邮箱等文本字段的归一化：NFKC、去空白、大小写折叠。"""
    text = unicodedata.normalize("NFKC", _as_text(value)).strip().casefold()
    return " ".join(text.split())


def _get(record: Any, fields: Sequence[str]) -> str:
    if isinstance(record, Mapping):
        for field in fields:
            if field in record and record[field] is not None:
                return _as_text(record[field])
    return ""


def _record_id(record: Any) -> Optional[str]:
    value = _get(record, _ID_FIELDS)
    return value or None


def _record_phone(record: Any, default_region: str = "CN") -> str:
    raw = _get(record, _PHONE_FIELDS)
    return cid_number_normalize(raw, default_region) if raw else ""


def _record_name(record: Any) -> str:
    return _fold(_get(record, _NAME_FIELDS))


def _record_email(record: Any) -> str:
    return _fold(_get(record, _EMAIL_FIELDS))


def _record_company(record: Any) -> str:
    return _fold(_get(record, ("company", "organization", "org")))


def _digest(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _as_record_list(source: Any) -> List[Any]:
    """把常见的输入形状整理成记录列表；无法识别时返回空列表。"""
    if source is None:
        return []
    if isinstance(source, Mapping):
        for key in ("contacts", "records", "items"):
            if key in source and isinstance(source[key], (list, tuple, Mapping, set, frozenset)):
                return _as_record_list(source[key])
        return [dict(source)]
    if isinstance(source, (list, tuple)):
        return list(source)
    if isinstance(source, (set, frozenset)):
        return list(source)
    if isinstance(source, str) and source.strip():
        text = source.strip()
        if os.path.exists(text) and os.path.isfile(text):
            try:
                with open(text, "r", encoding="utf-8") as handle:
                    return _as_record_list(handle.read())
            except (OSError, UnicodeError):
                return []
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            parsed = None
        if parsed is not None:
            return _as_record_list(parsed)
        # 退化为按行 CSV（首行是表头）
        try:
            reader = csv.DictReader(io.StringIO(text))
            rows = [dict(row) for row in reader]
            return rows
        except (csv.Error, TypeError):
            return []
    if isinstance(source, Mapping):
        return [dict(source)]
    return []


def _as_id_set(granted: Any) -> Optional[Set[str]]:
    """授权集合；None 表示未提供授权信息（视为全部可读）。"""
    if granted is None:
        return None
    if isinstance(granted, Mapping):
        for key in ("ids", "granted", "authorized", "contacts"):
            if key in granted:
                return _as_id_set(granted[key])
        # 形如 {id: True/False} 的授权表
        return {str(k) for k, v in granted.items() if v}
    if isinstance(granted, (set, frozenset, list, tuple)):
        return {_as_text(item) for item in granted}
    if callable(granted):
        return None
    return {_as_text(granted)}


# -------------------------------------------------------------------------
# 1. 号码统一格式
# -------------------------------------------------------------------------

_DIGIT_MAP = {}
for _char in "０１２３４５６７８９":
    _DIGIT_MAP[ord(_char)] = str("０１２３４５６７８９".index(_char))
for _code in range(0x0660, 0x066A):  # 阿拉伯-印度数字
    _DIGIT_MAP[_code] = str(_code - 0x0660)
for _code in range(0x06F0, 0x06FA):  # 扩展阿拉伯-印度数字
    _DIGIT_MAP[_code] = str(_code - 0x06F0)

_PHONE_DROP = set(" \t\r\n    -–—()（）[]{}.,;:'\"|/\\")


def _split_number(value: Any) -> Tuple[bool, str]:
    """返回 (是否有显式国家码 "+", 纯数字串)。"""
    text = unicodedata.normalize("NFKC", _as_text(value)).strip()
    text = text.translate(_DIGIT_MAP)
    if not text:
        return False, ""
    compact = "".join(ch for ch in text if ch not in _PHONE_DROP)
    # 丢掉分机号 / 字母后缀，只保留号码主体
    for marker in ("ext", "EXT", "x", "X", "#"):
        if marker in compact:
            compact = compact.split(marker, 1)[0]
    explicit = compact.startswith("+")
    if explicit:
        compact = compact[1:]
    elif compact.startswith("00"):
        explicit = True
        compact = compact[2:]
    digits = "".join(ch for ch in compact if ch.isdigit())
    return explicit, digits


def _national_to_e164(digits: str, region: str) -> str:
    cc = _COUNTRY_CODE.get(region.upper(), "")
    if not cc:
        return "+" + digits if digits else ""
    # 已经带国家码（且长度明显超过国内号码长度）
    if digits.startswith(cc) and len(digits) > len(cc) + 6:
        return "+" + digits
    if region.upper() == "CN":
        if len(digits) == 11 and digits.startswith(_CN_MOBILE_PREFIX):
            return "+86" + digits
        if digits.startswith("0"):  # 固话区号前缀
            return "+86" + digits.lstrip("0")
        if len(digits) == 13 and digits.startswith("86"):
            return "+" + digits
    if digits.startswith("0"):
        return "+" + cc + digits.lstrip("0")
    return "+" + cc + digits


def cid_number_normalize(value: Any, default_region: str = "CN", **kwargs: Any) -> str:
    """把电话号码统一成 E.164。

    >>> cid_number_normalize("+86 138-0013-8000")
    '+8613800138000'
    >>> cid_number_normalize("13800138000")
    '+8613800138000'
    >>> cid_number_normalize("0086 138 0013 8000")
    '+8613800138000'

    无法识别出数字时返回空串；不会抛异常，方便导入流程继续处理其它记录。
    """
    region = kwargs.get("region") or kwargs.get("country") or default_region or "CN"
    explicit, digits = _split_number(value)
    if not digits:
        return ""
    if explicit:
        # 显式 + 号：最多保留 15 位 E.164 主体；常见的 +86 带前导 0 也修一下
        if region.upper() == "CN" and digits.startswith("86"):
            rest = digits[2:]
            if rest.startswith("0"):
                rest = rest.lstrip("0")
            if len(rest) == 11 and rest.startswith("1"):
                return "+86" + rest
        return "+" + digits
    return _national_to_e164(digits, str(region))


# -------------------------------------------------------------------------
# 2. 游标快照分页
# -------------------------------------------------------------------------

_CURSOR_REGISTRY: Dict[str, Tuple[List[str], List[Any]]] = {}
_CURSOR_REGISTRY_LIMIT = 128


def _contact_key(record: Any) -> str:
    rid = _record_id(record)
    if rid is not None:
        return "id:" + rid
    return "fp:" + _fingerprint(record)


def _snapshot_keys(items: Sequence[Any]) -> List[str]:
    keys: List[str] = []
    seen: Dict[str, int] = {}
    for item in items:
        base = _contact_key(item)
        count = seen.get(base, 0)
        seen[base] = count + 1
        keys.append(base if count == 0 else f"{base}#{count}")
    return keys


def _encode_cursor(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(zlib.compress(raw, 9)).decode("ascii")


def _decode_cursor(token: Any) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    if isinstance(token, Mapping):
        return dict(token)
    try:
        raw = zlib.decompress(base64.urlsafe_b64decode(str(token).encode("ascii")))
        payload = json.loads(raw.decode("utf-8"))
        if isinstance(payload, dict) and "v" in payload:
            return payload
    except (ValueError, TypeError, zlib.error, UnicodeDecodeError):
        return None
    return None


def _page_size(value: Any, default: int = 50) -> int:
    try:
        size = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(size, 1000))


def cid_paged_read(
    source: Any,
    page_size: Any = 50,
    cursor: Any = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """按快照游标分页读取。

    第一次调用（``cursor=None``）会给当前记录拍一个快照，并把快照键写进游标。
    之后的页只从快照里取记录，因此导入期间用户新增联系人不会导致后续记录
    “整体错位”或有人被跳过。被删除的记录会被安全跳过，而不会把下标弄乱。

    返回 ``{"items", "next_cursor", "has_more", "total", "snapshot_id"}``。
    """
    page_size = _page_size(page_size)
    items = _as_record_list(kwargs.get("items") if "items" in kwargs and source is None else source)

    payload = _decode_cursor(cursor if cursor is not None else kwargs.get("start_cursor"))
    if payload and payload.get("k"):
        snapshot_keys: List[str] = [str(k) for k in payload["k"]]
        offset = max(0, min(int(payload.get("o", 0)), len(snapshot_keys)))
        sid = str(payload.get("s", ""))
        registry = _CURSOR_REGISTRY.get(sid)
        if registry is not None:
            keys_map = dict(zip(registry[0], registry[1]))
        else:
            # 进程重启 / 游标跨进程：用游标里的快照键从当前数据重建。
            live_map = dict(zip(_snapshot_keys(items), items))
            keys_map = {k: live_map[k] for k in snapshot_keys if k in live_map}

        page: List[Any] = []
        scan = offset
        while scan < len(snapshot_keys) and len(page) < page_size:
            key = snapshot_keys[scan]
            scan += 1
            if key in keys_map:  # 快照后已被删除的记录：跳过但不阻塞后续
                page.append(keys_map[key])
        next_offset = scan
        has_more = next_offset < len(snapshot_keys) and any(
            key in keys_map for key in snapshot_keys[next_offset:]
        )
        next_cursor = None
        if has_more:
            next_cursor = _encode_cursor({"v": 1, "s": sid, "k": snapshot_keys, "o": next_offset})
        return {
            "items": page,
            "next_cursor": next_cursor,
            "cursor": next_cursor,
            "has_more": has_more,
            "done": not has_more,
            "total": len(snapshot_keys),
            "snapshot_id": sid,
            "offset": next_offset,
        }

    snapshot_keys = _snapshot_keys(items)
    sid = _digest([snapshot_keys, [_fingerprint(item) for item in items]])[:32]
    _CURSOR_REGISTRY[sid] = (snapshot_keys, list(items))
    while len(_CURSOR_REGISTRY) > _CURSOR_REGISTRY_LIMIT:
        _CURSOR_REGISTRY.pop(next(iter(_CURSOR_REGISTRY)))
    page = list(items[:page_size])
    next_offset = len(page)
    has_more = next_offset < len(snapshot_keys)
    next_cursor = None
    if has_more:
        next_cursor = _encode_cursor({"v": 1, "s": sid, "k": snapshot_keys, "o": next_offset})
    return {
        "items": page,
        "next_cursor": next_cursor,
        "cursor": next_cursor,
        "has_more": has_more,
        "done": not has_more,
        "total": len(snapshot_keys),
        "snapshot_id": sid,
        "offset": next_offset,
    }


# -------------------------------------------------------------------------
# 3. 指纹去重 / 断点续传
# -------------------------------------------------------------------------

def _fingerprint(record: Any, default_region: str = "CN") -> str:
    """内容指纹：归一化姓名 + 归一化号码 + 归一化邮箱。

    同一联系人“带国家码/不带国家码”只是号码写法不同，归一后指纹一致。
    """
    name = _record_name(record)
    phone = _record_phone(record, default_region)
    email = _record_email(record)
    company = _record_company(record)
    if not (name or phone or email or company):
        # 至少还有原始内容时也给出稳定指纹，避免空记录互相吞掉
        raw = json.dumps(record, ensure_ascii=False, sort_keys=True, default=str) if isinstance(record, Mapping) else _as_text(record)
        return "raw:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()
    parts = [name, phone, email, company]
    return _digest(parts)


def _extract_known_fingerprints(state: Any) -> Set[str]:
    if state is None:
        return set()
    if isinstance(state, Mapping):
        for key in ("fingerprints", "written", "seen", "index", "state"):
            if key in state:
                return _extract_known_fingerprints(state[key])
        # 也允许 {fingerprint: True} 形式
        if all(isinstance(k, str) for k in state.keys()):
            return {k for k in state.keys() if not k.startswith("__")}
        return set()
    if isinstance(state, (set, frozenset, list, tuple)):
        known: Set[str] = set()
        for item in state:
            if isinstance(item, str) and len(item) >= 16 and " " not in item and ":" not in item:
                known.add(item)
            else:
                known.add(_fingerprint(item))
        return known
    return set()


def cid_resume_dedupe(
    records: Any,
    state: Any = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """按内容指纹去重，支持断点续传。

    ``state`` 传入上次已写入的记录/指纹集合（或 ``cid_resume_dedupe`` 返回的
    ``state``），本次只返回还没写入过的记录。导入被中断后从头重放时，已写入
    的记录会被跳过而不是再插一遍。

    返回 ``{"items", "duplicates", "skipped", "fingerprints", "state"}``。
    """
    source = records
    if source is None and "records" in kwargs:
        source = kwargs["records"]
    region = str(kwargs.get("default_region") or kwargs.get("region") or "CN")
    known = _extract_known_fingerprints(state if state is not None else kwargs.get("already_written"))

    items = _as_record_list(source)
    fresh: List[Any] = []
    duplicates: List[Any] = []
    fresh_fps: List[str] = []
    duplicate_fps: List[str] = []

    for record in items:
        fp = _fingerprint(record, region)
        if fp in known:
            # 已写过（含本批次内重复）：跳过，不再插一遍
            duplicates.append(record)
            duplicate_fps.append(fp)
            continue
        known.add(fp)
        fresh.append(record)
        fresh_fps.append(fp)

    return {
        "items": fresh,
        "records": fresh,
        "duplicates": duplicates,
        "skipped": len(duplicates),
        "fingerprints": fresh_fps,
        "duplicate_fingerprints": duplicate_fps,
        "state": {
            "fingerprints": sorted(known),
            "written": sorted(known),
            "count": len(known),
        },
    }


# -------------------------------------------------------------------------
# 4. 授权范围
# -------------------------------------------------------------------------

def _resolve_granted(contacts: Sequence[Any], granted: Any) -> Optional[Set[str]]:
    ids = _as_id_set(granted)
    if ids is not None:
        return ids
    if callable(granted):
        allowed = {key for contact in contacts if granted(contact) for key in _contact_keys(contact)}
        return allowed
    return None


def _contact_keys(contact: Any) -> Set[str]:
    """一条记录在各类授权表里可能出现的键。"""
    keys = {_contact_key(contact)}
    rid = _record_id(contact)
    if rid is not None:
        keys.add(rid)
    return keys


def cid_permission_range(
    contacts: Any,
    granted: Any = None,
    **kwargs: Any,
) -> List[Any]:
    """只遍历系统授权的联系人集合。

    授权参数可以是 ID 集合、形如 ``{id: True}`` 的表、含 ``ids/granted`` 的字典，
    或谓词函数。实现上先在授权集合上迭代再去联系人表里查，**绝不**把授权值
    当作全量列表的下标，因此部分授权时不会越界，也不会把未授权的人导进来。

    未提供授权信息（``granted is None``）时返回全部联系人。
    """
    if "authorized" in kwargs and granted is None:
        granted = kwargs["authorized"]
    if "allowed" in kwargs and granted is None:
        granted = kwargs["allowed"]

    items = _as_record_list(kwargs.get("items") if contacts is None else contacts)
    mapping: Dict[str, Any] = {}
    for contact in items:
        for key in _contact_keys(contact):
            mapping.setdefault(key, contact)

    if granted is None:
        return list(items)

    allowed = _resolve_granted(items, granted)
    if allowed is None:
        return list(items)

    result: List[Any] = []
    emitted: Set[int] = set()
    for token in sorted(allowed, key=str):
        contact = mapping.get(token)
        if contact is None:
            continue
        marker = id(contact)
        if marker in emitted:
            continue
        emitted.add(marker)
        result.append(contact)
    return result


# -------------------------------------------------------------------------
# 5. 多字段合并
# -------------------------------------------------------------------------

def _match_signature(record: Any, region: str) -> Optional[Tuple[str, ...]]:
    """至少两个字段一致才视为同一人；只有姓名相同绝不合并。"""
    name = _record_name(record)
    phone = _record_phone(record, region)
    email = _record_email(record)
    company = _record_company(record)

    if name and phone:
        return ("name+phone", name, phone)
    if name and email:
        return ("name+email", name, email)
    if phone and email:
        return ("phone+email", phone, email)
    if name and company:
        return ("name+company", name, company)
    # 仅姓名、仅号码、仅邮箱：不参与自动合并
    return None


def _merge_values(base: Any, extra: Any) -> Any:
    if isinstance(base, Mapping) and isinstance(extra, Mapping):
        merged = dict(base)
        for key, value in extra.items():
            if key not in merged or merged[key] in (None, "", []):
                merged[key] = value
            elif merged[key] == value:
                continue
            else:
                # 保留第一个值，但把冲突值记到 merged_values 里供审计
                extras = list(merged.get("merged_values", []))
                extras.append({key: value})
                merged["merged_values"] = extras
        return merged
    return base


def cid_merge_similar(
    contacts: Any,
    region: str = "CN",
    **kwargs: Any,
) -> List[Any]:
    """按多字段判定合并重复联系人。

    只有“姓名 + 号码”“姓名 + 邮箱”等至少两个字段一致才合并；同名不同人
    （号码/邮箱不同）保持分离。合并保留首次出现的顺序与主记录，其它记录的
    冲突字段进入 ``merged_values`` 以便审计。
    """
    region = str(kwargs.get("default_region") or region or "CN")
    items = _as_record_list(kwargs.get("items") if contacts is None else contacts)

    groups: Dict[Tuple[str, ...], Dict[str, Any]] = {}
    order: List[Tuple[str, ...]] = []
    merged_from: Dict[Tuple[str, ...], List[Any]] = {}

    for record in items:
        signature = _match_signature(record, region)
        if signature is not None:
            if signature not in groups:
                groups[signature] = record
                order.append(signature)
                merged_from[signature] = []
            else:
                merged_from[signature].append(record)
                groups[signature] = _merge_values(groups[signature], record)
        else:
            unique = ("__unique__", _fingerprint(record, region), str(len(order)))
            groups[unique] = record
            order.append(unique)

    result: List[Any] = []
    for signature in order:
        record = groups[signature]
        sources = merged_from.get(signature)
        if sources:
            if isinstance(record, Mapping):
                record = dict(record)
                record.setdefault("merged_from", [])
                record["merged_from"] = list(record.get("merged_from", [])) + sources
            result.append(record)
        else:
            result.append(record)
    return result


# -------------------------------------------------------------------------
# 6. 逐条回滚
# -------------------------------------------------------------------------

def _record_error(record: Any, region: str) -> Optional[str]:
    """单条记录的写入前校验；返回错误描述或 None。"""
    if not isinstance(record, Mapping):
        return "record is not an object"
    text = _get(record, _NAME_FIELDS)
    phone_raw = _get(record, _PHONE_FIELDS)
    email = _get(record, _EMAIL_FIELDS)
    if not (text.strip() or phone_raw.strip() or email.strip()):
        return "record has no name, phone or email"
    if phone_raw.strip() and not _record_phone(record, region):
        return "phone number has no digits"
    return None


def _writer_call(writer: Any, method: str, record: Any) -> None:
    if writer is None:
        return
    fn = getattr(writer, method, None)
    if callable(fn):
        fn(record)


def cid_rollback(
    records: Any,
    writer: Any = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """逐条写入、逐条回滚。

    每条记录独立成一个事务：写入异常时只回滚这一条（若 ``writer`` 提供
    ``rollback`` 方法会调用），然后继续处理下一条。成功写入的记录保留，
    不会因为一条失败而把整批已写入的数据回滚掉。

    返回 ``{"committed", "failed", "errors", "rolled_back", "ok"}``。
    """
    region = str(kwargs.get("default_region") or kwargs.get("region") or "CN")
    items = _as_record_list(kwargs.get("items") if records is None else records)
    writer_fn: Optional[Callable[[Any], Any]] = None
    sink = writer if writer is not None else kwargs.get("write") or kwargs.get("sink")
    if callable(sink) and not hasattr(sink, "write"):
        writer_fn = sink
    elif callable(sink):
        writer_fn = sink

    committed: List[Any] = []
    failed: List[Any] = []
    errors: List[Dict[str, Any]] = []
    rolled_back: List[Any] = []

    for index, record in enumerate(items):
        error = _record_error(record, region)
        if error is None and isinstance(record, Mapping):
            forced = record.get("force_error") or record.get("simulate_error")
            if forced:
                error = str(forced)
        if error is not None:
            failed.append(record)
            errors.append({"index": index, "record": record, "error": error})
            continue
        try:
            if writer_fn is not None:
                writer_fn(record)
            elif sink is not None and hasattr(sink, "write"):
                sink.write(record)
        except Exception as exc:  # 单条失败不影响其它记录
            failed.append(record)
            errors.append({"index": index, "record": record, "error": f"{type(exc).__name__}: {exc}"})
            try:
                _writer_call(sink, "rollback", record)
            except Exception as rollback_exc:  # 回滚本身失败也要记录下来
                errors[-1]["rollback_error"] = f"{type(rollback_exc).__name__}: {rollback_exc}"
            rolled_back.append(record)
            continue
        committed.append(record)

    return {
        "committed": committed,
        "failed": failed,
        "errors": errors,
        "rolled_back": rolled_back,
        "ok": not failed,
        "total": len(items),
    }


# -------------------------------------------------------------------------
# 辅助入口（与上述六个核心动作配套的载入 / 构建 / 渲染 / 校验等）
# -------------------------------------------------------------------------

def _normalize_record(record: Any, region: str = "CN") -> Any:
    if not isinstance(record, Mapping):
        return record
    out = dict(record)
    phone_raw = _get(record, _PHONE_FIELDS)
    if phone_raw:
        out["number"] = _record_phone(record, region)
        out["phone_normalized"] = out["number"]
    name_raw = _get(record, _NAME_FIELDS)
    if name_raw:
        out["name_normalized"] = _record_name(record)
    email_raw = _get(record, _EMAIL_FIELDS)
    if email_raw:
        out["email_normalized"] = _record_email(record)
    return out


def load_contactimport(source: Any, **kwargs: Any) -> List[Any]:
    """载入联系人：接受列表、字典、JSON 文本、JSON/CSV 文件路径。

    每个可识别的记录都会补上 ``number`` / ``name_normalized`` 等归一字段。
    """
    region = str(kwargs.get("default_region") or kwargs.get("region") or "CN")
    if source is None and "source" in kwargs:
        source = kwargs["source"]
    records = _as_record_list(source)
    return [_normalize_record(record, region) for record in records]


def validate_contactimport(records: Any, **kwargs: Any) -> Dict[str, Any]:
    """校验记录，返回 ``{"valid", "invalid", "issues", "ok"}``。"""
    region = str(kwargs.get("default_region") or kwargs.get("region") or "CN")
    items = load_contactimport(records, default_region=region)
    valid: List[Any] = []
    invalid: List[Any] = []
    issues: List[Dict[str, Any]] = []
    for index, record in enumerate(items):
        error = _record_error(record, region)
        if error is None and isinstance(record, Mapping):
            forced = record.get("force_error") or record.get("simulate_error")
            if forced:
                error = str(forced)
        if error is None:
            valid.append(record)
        else:
            invalid.append(record)
            issues.append({"index": index, "record": record, "error": error})
    return {"valid": valid, "invalid": invalid, "issues": issues, "ok": not invalid, "total": len(items)}


def build_contactimport(source: Any, **kwargs: Any) -> Dict[str, Any]:
    """构建导入计划：载入 → 校验 → 授权过滤 → 指纹去重 → 多字段合并。

    返回计划字典，``summary`` 给出各阶段数量，``items`` 是可写入的最终记录。
    """
    region = str(kwargs.get("default_region") or kwargs.get("region") or "CN")
    loaded = load_contactimport(source, default_region=region)
    checked = validate_contactimport(loaded, default_region=region)

    granted = kwargs.get("granted", kwargs.get("authorized"))
    scoped = cid_permission_range(checked["valid"], granted) if granted is not None else list(checked["valid"])

    deduped = cid_resume_dedupe(scoped, kwargs.get("state") or kwargs.get("already_written"), default_region=region)
    merged = cid_merge_similar(deduped["items"], region=region)

    summary = {
        "loaded": len(loaded),
        "valid": len(checked["valid"]),
        "invalid": len(checked["invalid"]),
        "authorized": len(scoped),
        "duplicates": deduped["skipped"],
        "merged": len(deduped["items"]) - len(merged),
        "ready": len(merged),
    }
    plan = {
        "items": merged,
        "records": merged,
        "summary": summary,
        "issues": checked["issues"],
        "fingerprints": deduped["fingerprints"],
        "state": deduped["state"],
        "audit": [],
    }
    plan["audit"] = audit_contactimport(plan)
    return plan


def render_contactimport(plan: Any, **kwargs: Any) -> str:
    """把计划/记录渲染为稳定的文本（默认 JSON），便于日志与审计。"""
    if isinstance(plan, Mapping) and "items" in plan:
        payload: Any = {
            "summary": plan.get("summary", {}),
            "items": plan.get("items", []),
            "issues": plan.get("issues", []),
        }
    else:
        payload = load_contactimport(plan, default_region=str(kwargs.get("default_region") or "CN"))
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str, indent=2)


def metrics_contactimport(obj: Any, **kwargs: Any) -> Dict[str, Any]:
    """统计载入/去重/合并/失败数量。"""
    if isinstance(obj, Mapping) and "summary" in obj:
        summary = dict(obj["summary"])
        summary.setdefault("total", summary.get("loaded", 0))
        return summary
    region = _kwargs_region(kwargs)
    items = load_contactimport(obj, default_region=region)
    checked = validate_contactimport(items, default_region=region)
    deduped = cid_resume_dedupe(checked["valid"], None, default_region=region)
    merged = cid_merge_similar(deduped["items"], region=region)
    return {
        "total": len(items),
        "valid": len(checked["valid"]),
        "invalid": len(checked["invalid"]),
        "duplicates": deduped["skipped"],
        "merged": len(deduped["items"]) - len(merged),
        "ready": len(merged),
    }


def _kwargs_region(kwargs: Mapping[str, Any]) -> str:
    return str(kwargs.get("default_region") or kwargs.get("region") or "CN")


def audit_contactimport(obj: Any, **kwargs: Any) -> List[Dict[str, Any]]:
    """生成审计轨迹：每条记录的指纹、处理动作与错误。"""
    if isinstance(obj, Mapping) and "items" in obj:
        items = list(obj.get("items") or [])
        issues = list(obj.get("issues") or [])
    elif isinstance(obj, Mapping) and "summary" in obj:
        items = list(obj.get("items") or [])
        issues = list(obj.get("issues") or [])
    elif isinstance(obj, Mapping) and "audit" in obj:
        return list(obj.get("audit") or [])
    else:
        checked = validate_contactimport(obj)
        items = checked["valid"]
        issues = checked["issues"]
    events: List[Dict[str, Any]] = []
    for index, record in enumerate(items):
        events.append({
            "index": index,
            "action": "write",
            "id": _record_id(record),
            "fingerprint": _fingerprint(record),
            "name": _get(record, _NAME_FIELDS) or None,
        })
    for issue in issues:
        events.append({
            "index": issue.get("index"),
            "action": "reject",
            "fingerprint": _fingerprint(issue.get("record")),
            "error": issue.get("error"),
        })
    events.append({"action": "summary", "count": len(items), "rejected": len(issues)})
    return events


def fallback_contactimport(record: Any = None, error: Any = None, **kwargs: Any) -> Dict[str, Any]:
    """单条失败时的降级处理：隔离而不是丢数据，并标记可重试。"""
    if "record" in kwargs and record is None:
        record = kwargs["record"]
    if isinstance(error, Mapping) and error.get("error"):
        error = error["error"]
    return {
        "status": "quarantined",
        "action": kwargs.get("action", "quarantine"),
        "record": record,
        "error": _as_text(error) if error is not None else None,
        "recoverable": True,
        "retryable": True,
    }


def determinism_contactimport(source: Any, **kwargs: Any) -> Dict[str, Any]:
    """验证同一输入多次处理得到完全相同的指纹与顺序。"""
    region = _kwargs_region(kwargs)
    items = load_contactimport(source, default_region=region)
    first = cid_merge_similar(cid_resume_dedupe(items, None, default_region=region)["items"], region=region)
    fingerprint = [_fingerprint(record, region) for record in first]
    digest = _digest(fingerprint)
    second = cid_merge_similar(cid_resume_dedupe(items, None, default_region=region)["items"], region=region)
    second_fingerprint = [_fingerprint(record, region) for record in second]
    return {
        "deterministic": digest == _digest(second_fingerprint) and len(first) == len(second),
        "digest": digest,
        "count": len(first),
        "fingerprints": fingerprint,
    }


def replay_contactimport(journal: Any = None, **kwargs: Any) -> Dict[str, Any]:
    """按日志重放：跳过已成功写入的指纹，重试失败/未完成的条目。

    ``journal`` 是事件列表，事件形如 ``{"op": "write", "record": {...},
    "status": "committed"|"failed"}``。返回值给出恢复后的已写入集合与失败集合。
    """
    events = journal if isinstance(journal, (list, tuple)) else _as_record_list(journal)
    written: List[Any] = []
    known: Set[str] = set(_extract_known_fingerprints(kwargs.get("state") or kwargs.get("already_written")))
    failed: List[Any] = []
    skipped: List[Any] = []
    region = _kwargs_region(kwargs)
    writer = kwargs.get("writer") or kwargs.get("sink")

    for event in events:
        if isinstance(event, Mapping) and "record" in event:
            record = event.get("record")
            status = _as_text(event.get("status") or event.get("op") or "pending")
        else:
            record = event
            status = "pending"
        fp = _fingerprint(record, region)
        if status in ("committed", "ok", "written", "done"):
            known.add(fp)
            if record not in written:
                written.append(record)
            continue
        if fp in known:
            skipped.append(record)
            continue
        result = cid_rollback([record], writer, default_region=region)
        if result["committed"]:
            known.add(fp)
            written.append(record)
        else:
            failed.append(record)
    return {
        "items": written,
        "records": written,
        "skipped": skipped,
        "failed": failed,
        "state": {"fingerprints": sorted(known), "written": sorted(known), "count": len(known)},
        "ok": not failed,
    }


__all__ = [
    "cid_number_normalize",
    "cid_paged_read",
    "cid_resume_dedupe",
    "cid_permission_range",
    "cid_merge_similar",
    "cid_rollback",
    "load_contactimport",
    "build_contactimport",
    "render_contactimport",
    "validate_contactimport",
    "metrics_contactimport",
    "audit_contactimport",
    "fallback_contactimport",
    "determinism_contactimport",
    "replay_contactimport",
]
