"""Upgrade an isolated Windows install, then run the installed app.

Use real installers only on a disposable runner. Local fixture runs can use a
package compiled with /DUpgradeTestBuild to avoid installation registry writes.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


OBSOLETE_RUNTIME_FILES = ('numpy/_core/legacy.pyd','numpy.libs/legacy.dll','obsolete-runtime-file.pyd')


def assert_obsolete_runtime_removed(internal):
    for name in OBSOLETE_RUNTIME_FILES:
        if (internal/name).exists():
            raise RuntimeError('Obsolete dependency survived upgrade: '+name)


def verify(installer, evidence, previous_installer=None):
    installer=Path(installer).resolve()
    evidence=Path(evidence).resolve(); evidence.mkdir(parents=True,exist_ok=True)
    if os.name != 'nt':
        raise RuntimeError('This installed upgrade check requires Windows')
    with tempfile.TemporaryDirectory(prefix='upgrade-check-',dir=evidence) as temporary:
        root=Path(temporary).resolve(); app=root/'app'; internal=app/'_internal'
        assert app.is_relative_to(root) and root.is_relative_to(evidence)
        flags={'creationflags':subprocess.CREATE_NO_WINDOW}
        install_args=['/VERYSILENT','/SUPPRESSMSGBOXES','/NORESTART','/NOICONS','/TASKS=',f'/DIR={app}']
        if previous_installer:
            previous=Path(previous_installer).resolve(strict=True)
            subprocess.run([str(previous),*install_args,f'/LOG={evidence/"previous-install.log"}'],
                           check=True,timeout=240,**flags)
            if not (app/'素材投放助手.exe').is_file() or not internal.is_dir():
                raise RuntimeError('Previous Windows installer did not populate the isolated app directory')
        for name in OBSOLETE_RUNTIME_FILES:
            path=internal/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'obsolete')
        preserved_user_files={}
        for name in ('runtime/desktop_config.json','runtime/recreation-workspace.json',
                     'runtime/recreation-schedule.json','runtime/micro-presets.json',
                     'runtime/recreation-upload-sequences.sqlite3','browser/keep-test-sentinel',
                     'output/素材再创作/old-batch/recreation.json','output/videos/keep.mp4'):
            path=app/name;path.parent.mkdir(parents=True,exist_ok=True)
            content=b'user-data-must-survive';path.write_bytes(content)
            preserved_user_files[name]=content
        subprocess.run([str(installer),*install_args,f'/LOG={evidence/"install.log"}'],
            check=True,timeout=240,**flags)
        assert_obsolete_runtime_removed(internal)
        for name,content in preserved_user_files.items():
            if (app/name).read_bytes()!=content:
                raise RuntimeError('User data changed during upgrade: '+name)
        profile=root/'isolated-profile';(profile/'runtime').mkdir(parents=True)
        (profile/'materials').mkdir()
        config={'output_root':str(profile/'materials'),'internal_browser_debug_port':9248,
                'platform_browser_data_path':str(profile/'browser')}
        (profile/'runtime/desktop_config.json').write_text(json.dumps(config),encoding='utf-8')
        env={**os.environ,'QT_QPA_PLATFORM':'offscreen','MATERIAL_ASSISTANT_HOME':str(profile),
             'MATERIAL_ASSISTANT_USER_HOME':str(profile/'user')}
        smoke=profile/'evidence'
        subprocess.run([str(app/'素材投放助手.exe'),'--smoke-ui',str(smoke)],
                       env=env,check=True,timeout=150,**flags)
        report=json.loads((smoke/'result.json').read_text(encoding='utf-8'))
        if not report.get('ok'):
            raise RuntimeError('Installed upgrade startup/processing check failed')
        for file in smoke.iterdir():
            if file.suffix in {'.json','.png'}:shutil.copy2(file,evidence/file.name)
        result={'ok':True,'obsolete_runtime_removed':True,'preserved_user_files':list(preserved_user_files),
                'installed_app_smoke_ok':True}
        if previous_installer:
            result.update(previous_installer=previous.name, candidate_installer=installer.name)
        (evidence/'upgrade-result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    return result


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installer',required=True,type=Path)
    parser.add_argument('--evidence',required=True,type=Path)
    parser.add_argument('--previous-installer',type=Path)
    args=parser.parse_args()
    print(json.dumps(verify(args.installer,args.evidence,args.previous_installer),ensure_ascii=False))
