from __future__ import annotations

import re
import os
import shutil
import json
import sqlite3
import filecmp
import time
import uuid
from threading import Lock
from datetime import date
from contextlib import closing
from pathlib import Path

from src.media import (
    FFmpegCancelled,
    MAXIMUM_UPLOAD_FILE_SIZE_BYTES,
    MINIMUM_VIDEO_BITRATE_KBPS,
    effective_video_bitrate_bps,
    transcode_for_upload_bitrate,
)


UPLOAD_BATCH_LIMIT = 50
PAID_SHORT_DRAMA_LINE = 'cltplay'
UPLOAD_NAME_PREFIX = "APP-繁花-王俨-改md5-情报台"
RECREATION_UPLOAD_PREFIXES = {'md5':'APP-繁花-王俨-改md5','micro':'APP-繁花-王俨-微创新'}
FIXED_DEPARTMENTS = [
    "IAP投放组", "代理组", "免费IAA投放部", "免费投放三组", "免费投放二组", "免费投放四组",
    "免费投放组", "厂商-代理", "合肥免费投放组", "客户端一组", "客户端二组", "小说投放一部",
    "广州-自投", "广州自投二组", "广点通投放组-广州", "快应用一组", "快应用三组", "快应用二组",
    "新媒体-自投", "新媒体-自投二组", "杭州小说投放三组", "杭州小说投放二组",
    "杭州小说投放四组", "杭州投放组", "杭州漫剧投放部", "杭州短剧投放一组", "河马代理组",
    "深圳免费投放组", "深圳小说投放部", "深圳投放组", "百度投放组", "自动化投放组",
    "自投四组", "设计部-短剧", "重庆-自投",
]

_STAGING_LOCKS_GUARD = Lock()
_STAGING_LOCKS: dict[str, Lock] = {}


def upload_size_within_limit(path, metadata):
    """Use persisted probe data when available, falling back to the file size."""
    try:
        size = int((metadata or {}).get("file_size_bytes") or 0)
    except (AttributeError, TypeError, ValueError):
        size = 0
    if size <= 0:
        try:
            size = Path(path).stat().st_size
        except OSError:
            return False
    return size <= MAXIMUM_UPLOAD_FILE_SIZE_BYTES


def _lock_for_staging_folder(target_folder: Path) -> Lock:
    key = str(target_folder.resolve())
    with _STAGING_LOCKS_GUARD:
        return _STAGING_LOCKS.setdefault(key, Lock())


def _replace_staged_file(temporary: Path, target: Path) -> None:
    """Replace a staged file, tolerating Windows' short-lived sharing locks."""
    for attempt in range(5):
        try:
            os.replace(temporary, target)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.025 * (attempt + 1))


def eligible_materials(rows, records, notes, selected_ids, *, require_files=True):
    selected = set(selected_ids)
    result = []
    for row in rows:
        video_id = row.get("video_id", "")
        record = records.get(video_id, {})
        path = Path(record.get("video_path", ""))
        unreviewed_download = (
            record.get("status") == "review_required"
            and record.get("reason") == "\u4ec5\u4e0b\u8f7d\uff0c\u672a\u8c03\u7528\u6a21\u578b"
        )
        if (
            video_id in selected
            and not row.get("input_error")
            and record.get("download") == "已下载"
            and (record.get("status") == "sample_clear" or unreviewed_download)
            and not notes.get(video_id, {}).get("blocked")
            and (not require_files or path.is_file())
        ):
            result.append({**row, "record": record})
    return result


def suggested_drama_name(materials):
    names = {
        str(item.get("source", {}).get("剧名", "")).strip()
        for item in materials
        if str(item.get("source", {}).get("剧名", "")).strip()
    }
    return names.pop() if len(names) == 1 else ""


def suggested_upload_drama_info(materials):
    """Return filename-derived upload details when every selected item agrees."""
    values = [
        (str(item.get("upload_drama_info", {}).get("drama_platform_id", "")).strip(),
         str(item.get("upload_drama_info", {}).get("drama_name", "")).strip())
        for item in materials
        if isinstance(item.get("upload_drama_info"), dict)
        and str(item["upload_drama_info"].get("drama_platform_id", "")).strip()
        and str(item["upload_drama_info"].get("drama_name", "")).strip()
    ]
    if len(values) != len(materials) or len(set(values)) != 1:
        return {}
    drama_platform_id, drama_name = values[0]
    return {"drama_platform_id": drama_platform_id, "drama_name": drama_name}


def safe_filename_part(value):
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", str(value).strip())
    cleaned = re.sub(r"\s+", " ", cleaned).rstrip(". ")
    return cleaned


def recreation_upload_namespace(drama, uploader, upload_date):
    return f'{safe_filename_part(drama)}-{safe_filename_part(uploader)}-{upload_date:%y%m%d}'.casefold()


def reserve_recreation_upload_sequences(path, requests, previous_names):
    """Reserve non-overlapping ranges before building any staging plan."""
    pending = list(requests)
    high_water = dict.fromkeys((key for key,_ in pending),0)
    prefixes = tuple(p.casefold()+'-' for p in RECREATION_UPLOAD_PREFIXES.values())
    for name in previous_names:
        stem = Path(name).stem.casefold()
        for prefix in prefixes:
            if not stem.startswith(prefix):
                continue
            key,_,suffix=stem[len(prefix):].rpartition('-')
            if key in high_water and re.fullmatch(r'[0-9]{1,12}',suffix):
                high_water[key]=max(high_water[key],int(suffix))
            break
    path=Path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    starts=[]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS upload_sequence (scope TEXT PRIMARY KEY, last INTEGER NOT NULL)')
        db.execute('BEGIN IMMEDIATE')
        for key,count in pending:
            row = db.execute('SELECT last FROM upload_sequence WHERE scope=?',(key,)).fetchone()
            start = max(row[0] if row else 0,high_water[key])+1
            db.execute('INSERT INTO upload_sequence VALUES (?, ?) ON CONFLICT(scope) DO UPDATE SET last=excluded.last',
                       (key,start+count-1))
            starts.append(start)
    return starts


def build_upload_plan(
    materials,
    *,
    drama_name,
    drama_platform_id,
    director,
    uploader_initials,
    upload_date=None,
    batch_limit=UPLOAD_BATCH_LIMIT,
    sequence_start=1,
):
    drama_name = safe_filename_part(drama_name)
    drama_platform_id = str(drama_platform_id).strip()
    director = str(director).strip()
    uploader_initials = safe_filename_part(uploader_initials)
    if not drama_name or not drama_platform_id:
        raise ValueError("请选择建议短剧并保存平台短剧 ID")
    if not director:
        raise ValueError("请选择编导")
    if not uploader_initials:
        raise ValueError("请填写上传人缩写")
    if not 1 <= batch_limit <= UPLOAD_BATCH_LIMIT:
        raise ValueError("单批上传数量必须在 1 到 50 之间")
    if not isinstance(sequence_start, int) or sequence_start < 1:
        raise ValueError('上传起始序号必须是正整数')

    upload_date = upload_date or date.today()
    items = []
    for sequence, material in enumerate(materials, sequence_start):
        record = material.get("record", {})
        enhanced = Path(record.get("bitrate_enhanced_path", ""))
        enhanced_metadata = record.get("bitrate_enhanced_metadata", {})
        use_enhanced = (
            enhanced.is_file()
            and effective_video_bitrate_bps(enhanced_metadata) > MINIMUM_VIDEO_BITRATE_KBPS * 1000
            and upload_size_within_limit(enhanced, enhanced_metadata)
        )
        original = enhanced if use_enhanced else Path(record.get("video_path", ""))
        suffix = original.suffix.lower() or ".mp4"
        prefix = UPLOAD_NAME_PREFIX
        processing_mode = material.get('processing_mode') or record.get('processing_mode')
        if processing_mode in RECREATION_UPLOAD_PREFIXES:
            prefix = RECREATION_UPLOAD_PREFIXES[processing_mode]
        name = f"{prefix}-{drama_name}-{uploader_initials}-{upload_date:%y%m%d}-{sequence:02d}{suffix}"
        items.append({
            "video_id": material.get("video_id", ""),
            "original_path": str(original),
            "upload_name": name,
            "drama_name": drama_name,
            "drama_platform_id": drama_platform_id,
            "director": director,
            "metadata": enhanced_metadata if use_enhanced else record.get("metadata", {}),
            "uses_bitrate_enhanced_copy": use_enhanced,
        })

    return [
        {"index": index // batch_limit + 1, "items": items[index:index + batch_limit]}
        for index in range(0, len(items), batch_limit)
    ]


def stage_upload_batch(batch, staging_root, *, normalize_bitrate=False):
    target_folder = Path(staging_root) / f"batch-{int(batch['index']):02d}"
    target_folder.mkdir(parents=True, exist_ok=True)
    with _lock_for_staging_folder(target_folder):
        return _stage_upload_batch(batch, target_folder, normalize_bitrate=normalize_bitrate)


def _stage_upload_batch(batch, target_folder: Path, *, normalize_bitrate=False):
    staged_items = []
    for item in batch.get("items", []):
        source = Path(item["original_path"])
        if not source.is_file():
            raise FileNotFoundError(f"待上传视频不存在：{source}")
        target = target_folder / item["upload_name"]
        source_metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        source_bitrate = effective_video_bitrate_bps(source_metadata)
        needs_bitrate_normalization = (
            normalize_bitrate
            and source_bitrate > 0
            and source_bitrate <= MINIMUM_VIDEO_BITRATE_KBPS * 1000
        )
        if target.exists():
            if not target.is_file():
                raise FileExistsError(f"上传暂存位置被目录占用：{target}")
            if not needs_bitrate_normalization and filecmp.cmp(source, target, shallow=False):
                staged_items.append({
                    **item,
                    "upload_path": str(target),
                    "bitrate_normalized": False,
                    "upload_metadata": source_metadata,
                })
                continue

        temporary = target.with_name(
            f".{target.stem}.{uuid.uuid4().hex}.tmp{target.suffix or '.mp4'}"
        )
        try:
            if needs_bitrate_normalization:
                upload_metadata = transcode_for_upload_bitrate(source, temporary)
            else:
                try:
                    os.link(source, temporary)
                except OSError:
                    shutil.copy2(source, temporary)
                upload_metadata = source_metadata
            _replace_staged_file(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        staged_items.append({
            **item,
            "upload_path": str(target),
            "bitrate_normalized": needs_bitrate_normalization,
            "upload_metadata": upload_metadata,
        })
    return {**batch, "items": staged_items, "folder": str(target_folder)}


def enhance_selected_bitrates(
    records,
    video_ids,
    output_folder,
    rows=None,
    item_completed=None,
    item_failed=None,
    item_started=None,
    item_phase=None,
    should_stop=None,
):
    output_folder = Path(output_folder)
    output_folder.mkdir(parents=True, exist_ok=True)
    drama_by_video_id = {
        str(row.get("video_id") or ""): str((row.get("source") or {}).get("剧名") or "").strip()
        for row in (rows or [])
    }
    enhanced = {}
    total = len(video_ids)
    for index, video_id in enumerate(video_ids, 1):
        if should_stop and should_stop():
            break
        if item_started:
            item_started(video_id, index, total)
        record = records.get(video_id, {})
        existing = Path(record.get("bitrate_enhanced_path", ""))
        existing_metadata = record.get("bitrate_enhanced_metadata", {})
        if (
            existing.is_file()
            and effective_video_bitrate_bps(existing_metadata) > MINIMUM_VIDEO_BITRATE_KBPS * 1000
            and upload_size_within_limit(existing, existing_metadata)
        ):
            values = {
                "bitrate_enhanced_path": str(existing.resolve()),
                "bitrate_enhanced_metadata": existing_metadata,
            }
            enhanced[video_id] = values
            if item_completed:
                item_completed(video_id, values)
            continue
        source = Path(record.get("video_path", ""))
        source_bitrate = effective_video_bitrate_bps(record.get("metadata"))
        if (
            not source.is_file()
            or source_bitrate <= 0
            or source_bitrate > MINIMUM_VIDEO_BITRATE_KBPS * 1000
        ):
            continue
        drama = safe_filename_part(drama_by_video_id.get(str(video_id), "")) or "未命名剧集"
        target = output_folder / drama / f"{safe_filename_part(video_id)}.mp4"
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            stop_argument = {"should_stop": should_stop} if should_stop else {}
            if item_phase:
                metadata = transcode_for_upload_bitrate(
                    source,
                    target,
                    progress=lambda phase: item_phase(video_id, phase),
                    **stop_argument,
                )
            else:
                metadata = transcode_for_upload_bitrate(source, target, **stop_argument)
        except FFmpegCancelled:
            # The caller treats this as a clean pause; do not report a failed
            # material or start another transcode.
            break
        except Exception as exc:
            if item_failed:
                item_failed(video_id, exc)
            continue
        values = {
            "bitrate_enhanced_path": str(target.resolve()),
            "bitrate_enhanced_metadata": metadata,
        }
        enhanced[video_id] = values
        if item_completed:
            item_completed(video_id, values)
    return enhanced


def load_upload_preferences(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    stored_dramas = data.get("dramas") if isinstance(data.get("dramas"), dict) else {}
    dramas = {}
    for name, stored in stored_dramas.items():
        if not isinstance(stored, dict):
            continue
        ids = stored.get("ids") if isinstance(stored.get("ids"), dict) else {}
        ids = {
            str(platform_id): {"director": str(details.get("director", "")).strip()}
            for platform_id, details in ids.items()
            if str(platform_id).strip() and isinstance(details, dict)
        }
        legacy_id = str(stored.get("platform_id", "")).strip()
        if legacy_id:
            ids.setdefault(legacy_id, {"director": str(stored.get("director", "")).strip()})
        last_id = str(stored.get("last_id", legacy_id)).strip()
        dramas[str(name)] = {"ids": ids, "last_id": last_id if last_id in ids else next(iter(ids), "")}
    return {
        "dramas": dramas,
        "uploader_initials": str(data.get("uploader_initials", "")).strip(),
        "default_director": str(data.get("default_director") or "").strip(),
        "business_line": PAID_SHORT_DRAMA_LINE if data.get("business_line") == PAID_SHORT_DRAMA_LINE else "",
    }


def upload_preference_entries(preferences):
    entries = []
    for drama_name, drama in preferences.get("dramas", {}).items():
        for platform_id, details in drama.get("ids", {}).items():
            entries.append({
                "drama_name": str(drama_name),
                "drama_platform_id": str(platform_id),
                "director": str(details.get("director", "")).strip(),
            })
    return sorted(entries, key=lambda item: (item["drama_name"], item["drama_platform_id"]))


def _write_upload_preferences(path, preferences):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(preferences, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def remember_upload_preferences(path, *, drama_name, drama_platform_id, director, uploader_initials):
    preferences = load_upload_preferences(path)
    name = str(drama_name).strip()
    platform_id = str(drama_platform_id).strip()
    drama = preferences["dramas"].setdefault(name, {"ids": {}, "last_id": ""})
    drama["ids"][platform_id] = {"director": str(director).strip()}
    drama["last_id"] = platform_id
    preferences["uploader_initials"] = str(uploader_initials).strip()
    _write_upload_preferences(path, preferences)


def remember_default_director(path, director):
    preferences = load_upload_preferences(path)
    preferences['default_director'] = director.strip()
    _write_upload_preferences(path, preferences)
    return preferences


def remember_business_line(path, line):
    if line not in ('', PAID_SHORT_DRAMA_LINE):
        raise ValueError('不支持的可用业务线')
    preferences = load_upload_preferences(path)
    preferences['business_line'] = line
    _write_upload_preferences(path, preferences)
    return preferences


def forget_upload_preference(path, drama_name, drama_platform_id):
    preferences = load_upload_preferences(path)
    name = str(drama_name).strip()
    platform_id = str(drama_platform_id).strip()
    drama = preferences["dramas"].get(name)
    if not drama or platform_id not in drama.get("ids", {}):
        return False
    del drama["ids"][platform_id]
    if not drama["ids"]:
        del preferences["dramas"][name]
    else:
        drama["last_id"] = next(iter(drama["ids"]))
    _write_upload_preferences(path, preferences)
    return True
