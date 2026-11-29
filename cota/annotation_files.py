"""One editable Policy format for authored examples and transcript-derived edits."""
import json
from pathlib import Path

import yaml

from cota.policy import PolicyCatalog, _StrictLoader
from cota.conversation import visible_text


class _WorksheetDumper(yaml.SafeDumper):
    pass


def _string(dumper, value):
    return dumper.represent_scalar('tag:yaml.org,2002:str', value, style='|' if '\n' in value else None)


_WorksheetDumper.add_representer(str, _string)


def export_worksheet(dst):
    return dialogue_worksheet(dst.session_id, ((e.type, e.payload) for e in dst.events
                                              if e.type in ('user_utter', 'bot_utter')))


def dialogue_worksheet(session_id, utterances):
    steps = []
    for kind, payload in utterances:
        text = visible_text(payload)
        if payload.get('attachments'):
            text = (text + '\n' if text else '') + '[附件：' + '、'.join(a['name'] for a in payload['attachments']) + ']'
        if kind == 'user_utter' and text.strip():
            steps.append({'user': text})
        elif kind == 'bot_utter' and text.strip():
            if steps and 'bot' in steps[-1]:
                steps[-1]['bot'].append({'reply': text})
            else:
                steps.append({'bot': [{'reply': text}]})
    # Observed reads are not prescribed business behavior, and model reasoning
    # is never exported as an operator-authored thought. Tool outputs are not
    # automatically attributed to a Skill or summarized as an authored result.
    # Incomplete transcripts
    # are editable drafts; a completed bot example is required on import/load.
    return {'policies': [{'name': f'对话案例-{session_id}', 'steps': steps}]}


def worksheet_text(document, source=None):
    # A comment keeps provenance out of the authored Policy schema and model input.
    origin = '# Cota Trace: ' + json.dumps(source, ensure_ascii=True) + '\n' if source else ''
    return origin + ("# 按对话顺序填写 steps；每项是 user 或 bot。\n"
            "# bot 是有序列表：可多次填写 thought、skills、result、reply，每项只写一个字段。\n"
            "# thought 写业务判断；skills: [能力名称]；reply 写话术示例。\n"
            "# result 写示例结果条件（可选），不是实际工具结果；不同结果可分别写成命名案例。\n"
            "# 可以改写用户表达、增加/删除步骤、组合多个能力，也可从零编写 policies。\n"
            "# 来自真实对话的回复只是待审核草稿；读取记录不会自动变成正确的业务步骤。\n"
            "# 保存和编辑本文件不会修改真实执行记录。\n\n"
            + yaml.dump(document, Dumper=_WorksheetDumper, allow_unicode=True, sort_keys=False, width=100))


def read_worksheet(path, **budgets):
    try:
        document = yaml.load(Path(path).read_text(encoding='utf-8'), Loader=_StrictLoader)
    except yaml.YAMLError as exc:
        raise ValueError(f'Policy YAML 格式错误：{exc}') from exc
    policies = PolicyCatalog.from_document(document, **budgets).policies
    if not policies:
        raise ValueError('请填写至少一条 Policy')
    return {'policies': policies}


def write_worksheet(path, document, source=None):
    """Write a new editable file; never write back to conversation history."""
    text = worksheet_text(document, source)
    path = Path(path)
    with path.open('x', encoding='utf-8') as output:
        try:
            output.write(text)
            output.flush()
        except Exception:
            path.unlink(missing_ok=True)
            raise
