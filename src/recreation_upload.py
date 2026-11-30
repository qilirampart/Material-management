"""Upload the selected file widget only; never save or submit a platform form."""
import json
import time
from websocket import WebSocketTimeoutException
from src.edge_cdp import evaluate_edge_page
from src.recreation_platform import RecreationPlatformError
from src.recreation import RecreationBatch


class UploadNotStarted(RecreationPlatformError):
    """The page explicitly refused the upload before clicking."""


STATUS_TIMEOUTS = (WebSocketTimeoutException, TimeoutError)


def record_upload(group, attempt_id, status, uploaded=0, *, names=(), receipt=()):
    batch = RecreationBatch.load(group['folder'], recover_interrupted=False)
    entries = batch.state.setdefault('uploads', [])
    previous = {}
    if attempt_id:
        previous = next((entry for entry in entries if entry.get('attempt_id') == attempt_id), {})
        entries[:] = [entry for entry in entries if entry.get('attempt_id') != attempt_id]
    if status:
        files = [x['path'] for x in group['outputs']]
        entry = {'attempt_id': attempt_id, 'status': status, 'drama_id': group['drama_id'],
                 'files': files, 'platform_names': dict(zip(files, names)) if names else previous.get('platform_names', {}),
                 'uploaded': uploaded, 'submitted': status == 'submitted'}
        if status == 'submitted':
            if len(receipt) != len(files) or len(set(receipt)) != len(files):
                raise ValueError('审核回执与本批数量不一致')
            entry['receipt_ids'] = list(receipt)
        entries.append(entry)
    batch.save()


def reconcile_upload(folder, paths, uploaded, *, submission=False):
    """Resolve only files explicitly checked against the platform by the operator."""
    batch = RecreationBatch.load(folder, recover_interrupted=False)
    resolved = set()
    entries = []
    for entry in batch.state.get('uploads', []):
        status = 'submission_review' if submission else 'review'
        matches = [path for path in entry['files'] if path in paths] if entry.get('status') == status else []
        if not matches:
            entries.append(entry)
            continue
        resolved.update(matches)
        remaining = [path for path in entry['files'] if path not in paths]
        names = entry.get('platform_names', {})
        if remaining:
            entries.append({**entry, 'files': remaining, 'platform_names': {p: names[p] for p in remaining if p in names}})
        if uploaded or submission:
            new_status = 'submitted' if submission and uploaded else 'uploaded'
            entries.append({**entry, 'attempt_id': None, 'status': new_status, 'submitted': new_status=='submitted',
                            'files': matches, 'platform_names': {p: names[p] for p in matches if p in names},
                            'uploaded': len(matches)})
    if resolved:
        batch.state['uploads'] = entries
        batch.save()
    return len(resolved)


def upload_script(names=None, drama_id=None, *, start=False, business_line=''):
    payload = json.dumps({'names': names or [], 'drama': str(drama_id or ''), 'start': start,
                          'businessLine': business_line}, ensure_ascii=False)
    return """(() => {
      const args=__PAYLOAD__;
      const main=[...document.querySelectorAll('iframe')].find(f=>new URL(f.src).pathname==='/market-admin/material/material');
      const frame=[...(main?.contentDocument?.querySelectorAll('iframe')||[])].filter(f=>f.src.includes('material_add')).at(-1);
      if(!frame)return args.start?{error:'请先打开素材上传表单'}:{no_form:true};
      if(!frame.contentDocument)return {error:'素材上传表单尚未加载'};
      const w=frame.contentWindow,d=frame.contentDocument,api=w.formSelects||w.layui?.formSelects;
      const input=d.querySelector(d.querySelector('#isShowOssUpload')?.value==='1'?'#uploadVideoFileOss':'#uploadVideoFile');
      const box=input?.closest('.file-input'), manager=w.MaterialInfoDlg;
      if(!input||!box||!manager)return {error:'视频上传控件尚未加载'};
      const previews=[...box.querySelectorAll('.file-preview-frame')];
      const state={uploaded:manager.uploadVideoFiles?.length||0,
        running:!!(manager.isOssUploading||manager.isOssUploadInFlight?.()),
        uploaded_names:(manager.uploadVideoFiles||[]).map(file=>String(file.fileName||file.name||'')),
        drama_ids:(api?.value('bookIdSelect','val')||[]).map(String),
        success:previews.filter(p=>p.classList.contains('file-preview-success')).length,
        failed:previews.filter(p=>p.classList.contains('file-preview-error')).length,
        progress:box.querySelector('.file-total-progress')?.innerText||'',
        unsaved:!!d.querySelector('#uploadSaveFlag')?.value,
        selected:input.files?.length||0};
      if(!args.start)return state;
      const names=[...input.files].map(f=>f.name);
      if(JSON.stringify(names)!==JSON.stringify(args.names))return {error:'文件选择与本批次不一致，未启动上传'};
      if(!api?.value('bookIdSelect','val')?.map(String).includes(args.drama))return {error:'平台剧目与当前上传批次不一致'};
      if(JSON.stringify(api?.value('deptSelect','val'))!==JSON.stringify(['客户端二组']))return {error:'可见部门不正确，未上传'};
      if(args.businessLine&&(d.querySelector('input[name="usablePlineFormMode"]:checked')?.value!=='specified'||
          JSON.stringify(api?.value('usablePlineFormSelect','val'))!==JSON.stringify([args.businessLine])))
        return {error:'可用业务线与本批设置不一致，未上传'};
      if(state.running||state.uploaded||state.unsaved)return {error:'当前表单已有上传或未提交内容，请先手动处理，不会覆盖'};
      const b=box.querySelector('button.fileinput-upload');
      if(!b||b.disabled||b.title!=='上传选中文件')return {error:'未找到可用的上传选中文件按钮'};
      b.click();return {started:true};
    })()""".replace('__PAYLOAD__', payload)


def read_upload_state(ws_url):
    """Read only: a failed socket can never cause the upload click to be replayed."""
    for attempt in range(3):
        try:
            state = evaluate_edge_page(ws_url, upload_script())
        except STATUS_TIMEOUTS:
            if attempt == 2:
                raise RecreationPlatformError('读取智投上传状态连续超时；请核对本批，不会重复上传') from None
            time.sleep(attempt + 1)
        else:
            if not isinstance(state, dict):
                raise RecreationPlatformError('无法读取智投上传状态；请核对本批')
            return state


def matches_completed_upload(state, names, drama_id):
    def normalized(items):
        if not isinstance(items, (list, tuple)) or not all(isinstance(x, str) and x for x in items):
            return []
        return sorted(x[:-4] if x.lower().endswith('.mp4') else x for x in items)
    expected = normalized(names)
    return bool(expected and len(set(expected)) == len(expected)
                and state.get('running') is False and state.get('failed') == 0
                and state.get('uploaded') == state.get('success') == len(expected)
                and state.get('drama_ids') == [str(drama_id)]
                and normalized(state.get('uploaded_names')) == expected)


def upload_files(ws_url, names, drama_id, *, progress=None, should_stop=None, timeout=1800, business_line=''):
    if should_stop and should_stop():
        return {'stopped': True, 'message': '已停止自动上传，未启动文件传输'}
    try:
        result = evaluate_edge_page(ws_url, upload_script(names, drama_id, start=True, business_line=business_line))
    except STATUS_TIMEOUTS:
        pass  # The click may already have landed in the browser. Only poll.
    else:
        if isinstance(result, dict) and result.get('error'):
            raise UploadNotStarted(result['error'])
        # A missing acknowledgement is ambiguous just like a timed-out read.
    deadline = time.monotonic() + timeout
    startup_deadline = min(deadline, time.monotonic() + 20)
    observed_transfer = False
    while time.monotonic() < deadline:
        # Do not close the browser while its website upload is in flight. A stop
        # request prevents subsequent work and waits for this transfer to finish.
        state = read_upload_state(ws_url)
        if state.get('error') or state.get('no_form'):
            raise RecreationPlatformError(state.get('error', '上传表单已关闭，结果待核对'))
        if progress:
            progress(state)
        observed_transfer |= bool(state['running'] or state['uploaded'] or state['success'] or state['failed'])
        if state['failed'] and not state['running']:
            raise RecreationPlatformError('平台上传未全部成功，请在登录页检查；未自动重复上传或提交')
        if not state['running'] and state['uploaded'] == len(names) and state['success'] == len(names):
            if matches_completed_upload(state, names, drama_id):
                return {**state, 'stopped': False}
            raise RecreationPlatformError('平台成功文件名单或剧目与本批不一致，请核对；不会重传')
        if not observed_transfer and time.monotonic() >= startup_deadline:
            raise RecreationPlatformError('点击后未观察到上传进度，请在智投核对；不会自动重复点击')
        time.sleep(1)
    raise RecreationPlatformError('平台上传等待超时，请先查看当前表单；不会自动重复上传')
