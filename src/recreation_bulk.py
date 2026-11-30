"""One manual multi-drama run; no upload actions or changes to the regular queue."""
import json
from datetime import date
from pathlib import Path

from src.batch import save_json
from src.recreation import RecreationBatch, RecreationStopped
from src.recreation_platform import DownloadQueueBlocked, RecreationPlatformError
from src.recreation_schedule import run_schedule, validate_schedule


MAX_BULK_DRAMAS = 30


def read_bulk(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None
    try:
        start, end = map(date.fromisoformat, data['dates'])
        jobs = data['jobs']
        root = Path(data['root']).resolve()
        validate_schedule(data['task'])
        if (data['schema'] != 1 or not 1 <= len(jobs) <= MAX_BULK_DRAMAS
                or start > end or data['task']['mode'] not in ('md5', 'micro')):
            raise ValueError
        ids, folders = set(), set()
        for job in jobs:
            folder = Path(job['folder']).resolve()
            if (not job['id'].isdigit() or job['id'] in ids or folder in folders
                    or folder.parent != root or not isinstance(job['name'], str)
                    or job['state'] not in ('pending', 'done', 'failed')
                    or not isinstance(job.get('detail', ''), str)):
                raise ValueError
            ids.add(job['id'])
            folders.add(folder)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ValueError('批量任务记录无效；原批次文件保留，可从历史批次继续手动处理。') from exc
    return data


def save_bulk(path, plan):
    path.parent.mkdir(parents=True, exist_ok=True)
    save_json(path, plan)


def open_bulk_batch(job):
    batch = RecreationBatch.load(job['folder'])
    if [str(item['id']) for item in batch.state['dramas']] != [job['id']]:
        raise ValueError('批次剧目 ID 与计划不一致')
    return batch


def run_bulk(plan, client, history, load_batch, persist, should_stop, *, progress=None):
    """Complete independent dramas in order; retry only unfinished work on disk."""
    def save_result(job, state, detail):
        job.update(state=state, detail=detail)
        persist(plan)
        if progress:
            progress({'phase': 'job_result', 'drama': job['name'] or job['id'], 'detail': detail})

    for index, job in enumerate(plan['jobs'], 1):
        if job['state'] == 'done':
            continue
        if should_stop():
            return {'paused': True, 'message': '已暂停；已完成的素材和成品保留。'}
        def report(event):
            if progress:
                progress({**event, 'bulk_index': index, 'bulk_total': len(plan['jobs']),
                          'bulk_drama': job['name'] or job['id']})
        report({'phase': 'job_start'})
        try:
            batch = load_batch(job)
            task = {**plan['task'], 'drama': job['id']}
            result = run_schedule(task, batch, client, history, tuple(plan['dates']), should_stop,
                                  progress=report, include_previously_downloaded=True)
            job['name'] = batch.state['dramas'][0]['name'] or job['name']
        except RecreationStopped:
            return {'paused': True, 'message': '已暂停；已完成的素材和成品保留。'}
        except DownloadQueueBlocked as exc:
            save_result(job, 'pending', str(exc))
            return {'paused': True, 'message': str(exc)}
        except FileNotFoundError:
            save_result(job, 'failed', '批次记录不存在；原有文件未删除。')
            continue
        except (ValueError, RecreationPlatformError) as exc:
            save_result(job, 'failed', str(exc))
            continue
        if not result['done'] and not result.get('attention'):
            save_result(job, 'pending', result['message'])
            return {'paused': True, 'message': result['message']}
        state = 'done' if result['done'] and not result.get('retry_ids') else 'failed'
        save_result(job, state, result['message'])

    done = sum(job['state'] == 'done' for job in plan['jobs'])
    failed = len(plan['jobs']) - done
    return {'paused': False, 'attention': bool(failed),
            'message': f'本轮结束：完成 {done} 部、待重试 {failed} 部。成品可在自动上传页核对。'}
