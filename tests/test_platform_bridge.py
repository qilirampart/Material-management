import json
import subprocess
import unittest

from src.platform_bridge import (
    build_json_result_script,
    build_read_upload_selection_script,
    build_upload_file_input_script,
    build_upload_form_script,
    parse_json_result,
)


class PlatformBridgeTests(unittest.TestCase):
    def test_business_line_fill_requires_platform_option_and_verified_selection(self):
        scripts = [build_upload_form_script(director='测试', drama_name='一剧',
                   drama_platform_id='4100', file_count=1, request_file_dialog=False,
                   business_line=line) for line in ('', 'cltplay')]
        code = r"""
          let radioClicks=0, offered=false, accept=true;
          const selected={bookIdSelect:['4100']};
          const option={value:'cltplay'};
          const radio={checked:false,value:'specified',dispatchEvent(){},
            nextElementSibling:{matches:()=>true,click(){radioClicks++;radio.checked=true;}}};
          const doc={querySelectorAll:s=>s.includes('usablePlineFormMode')?[radio]:
              ['原创','短剧','play','-1','1'].map(value=>({value,checked:true})),
            querySelector:s=>s==='#sourceType'?{value:'video'}:s.includes('usablePlineFormMode')?radio:
              s.includes('usablePlineFormSelect')?{options:offered?[option]:[]}:{}};
          const win={getComputedStyle:()=>({display:'block'}),formSelects:{render(){},
            value(name, v){if(v==='val')return selected[name]||[];
              if(name!=='usablePlineFormSelect'||accept)selected[name]=v;}}};
          const frame={src:'https://market.wuread.cn/material_add',contentDocument:doc,contentWindow:win};
          const parent={src:'https://market.wuread.cn/market-admin/material/material',
                        contentDocument:{querySelectorAll:()=>[frame]}};
          const document={querySelectorAll:()=>[parent]};
        """ + 'const scripts=' + json.dumps(scripts) + r""";
          const original=eval(scripts[0]), unavailable=eval(scripts[1]);
          offered=true;accept=false;const ignored=eval(scripts[1]);
          accept=true;const set=eval(scripts[1]);
          console.log(JSON.stringify({original,unavailable,ignored,set,radioClicks,selected}));
        """
        result = subprocess.run(['node', '-e', code], capture_output=True, encoding='utf-8', check=True)
        data = json.loads(result.stdout)
        self.assertTrue(data['original']['ok'])
        self.assertIn('未提供', data['unavailable']['message'])
        self.assertIn('未设置成功', data['ignored']['message'])
        self.assertTrue(data['set']['ok'])
        self.assertEqual(data['radioClicks'], 1)
        self.assertEqual(data['selected']['usablePlineFormSelect'], ['cltplay'])

    def test_recreation_departments_do_not_change_original_workflow(self):
        recreation = build_upload_form_script(director='王俨', drama_name='测试剧',
            drama_platform_id='4100', file_count=1, departments=['客户端二组'])
        self.assertIn('"departments": ["客户端二组"]', recreation)
        original = build_upload_form_script(director='王俨', drama_name='测试剧',
            drama_platform_id='4100', file_count=1)
        self.assertIn('IAP投放组', original)

    def test_qt_browser_result_is_json_serialized_and_parsed(self):
        script = "(() => ({ok:true, code:'READY'}))()"

        self.assertEqual(build_json_result_script(script), f"JSON.stringify({script})")
        self.assertEqual(parse_json_result('{"ok":true,"code":"READY"}'), {"ok": True, "code": "READY"})
        self.assertEqual(parse_json_result(""), {})

    def test_read_script_extracts_platform_director_and_drama_selection(self):
        script = build_read_upload_selection_script()

        self.assertIn("directorSelect", script)
        self.assertIn("bookIdSelect", script)
        self.assertIn("selectedOptions", script)
        self.assertNotIn("click()", script)

    def test_file_input_script_targets_upload_form_without_submitting(self):
        script = build_upload_file_input_script()

        self.assertIn("uploadVideoFile", script)
        self.assertIn("uploadVideoFileOss", script)
        self.assertIn("isShowOssUpload", script)
        self.assertIn("material_add", script)
        self.assertNotIn("click()", script)

    def test_script_contains_upload_fields_without_draft_or_review_actions(self):
        script = build_upload_form_script(
            director="王俨",
            drama_name="婚房门后的秘密",
            drama_platform_id="98765",
            file_count=2,
        )

        self.assertIn("uploadVideoFile", script)
        self.assertIn("sponsorSelect", script)
        self.assertIn("deptSelect", script)
        self.assertIn("bookIdSelect", script)
        self.assertIn("BOOK_SEARCH_STARTED", script)
        self.assertIn("SOURCE_TYPE_CHANGING", script)
        self.assertIn("onChangeSourceType", script)
        self.assertIn("xm-select-input", script)
        self.assertIn("onChangeAdTargetType", script)
        self.assertNotIn("#ensure", script)
        self.assertNotIn("提交审核", script)
        self.assertNotIn("保存草稿", script)

    def test_dynamic_values_are_serialized_as_json_data(self):
        drama = '剧名"\\换行\n测试'
        script = build_upload_form_script(
            director="编导'测试",
            drama_name=drama,
            drama_platform_id="12",
            file_count=1,
        )

        self.assertIn(json.dumps(drama, ensure_ascii=False), script)
        self.assertIn(json.dumps("编导'测试", ensure_ascii=False), script)


if __name__ == "__main__":
    unittest.main()
