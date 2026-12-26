# -*- coding: utf-8 -*-
PLUGIN_MANIFEST = {'schema_version': 1,
 'id': 'text-helper',
 'name': '文本处理示例',
 'version': '1.0.0',
 'description': '按行去重或排序文本，演示参数、运行日志和插件数据保存。',
 'author': 'TgtoDrive',
 'timeout': 30,
 'inputs': [{'name': 'text',
             'label': '待处理文本',
             'type': 'textarea',
             'required': True,
             'default': '苹果\n香蕉\n苹果',
             'placeholder': '每行一项'},
            {'name': 'action',
             'label': '处理方式',
             'type': 'select',
             'default': 'unique',
             'options': [{'label': '去重（保留顺序）', 'value': 'unique'},
                         {'label': '排序', 'value': 'sort'}]},
            {'name': 'strip', 'label': '清理每行首尾空白', 'type': 'boolean', 'default': True}]}

"""TgtoDrive Python 插件：只使用 Python 标准库。"""
import json
from pathlib import Path


def run(params, context):
    lines = params["text"].splitlines()
    if params.get("strip", True):
        lines = [line.strip() for line in lines]
    original_count = len(lines)
    if params.get("action", "unique") == "unique":
        lines = list(dict.fromkeys(lines))
    else:
        lines = sorted(lines)

    # 写到 data_dir 的数据会在更新插件后保留；卸载时删除。
    stats_file = Path(context["data_dir"]) / "stats.json"
    try:
        count = int(json.loads(stats_file.read_text(encoding="utf-8"))["runs"])
    except (OSError, ValueError, KeyError, TypeError):
        count = 0
    stats_file.write_text(json.dumps({"runs": count + 1}), encoding="utf-8")
    print(f"已处理 {original_count} 行，输出 {len(lines)} 行")
    return {
        "output": "\n".join(lines),
        "input_lines": original_count,
        "output_lines": len(lines),
        "runs": count + 1,
    }
