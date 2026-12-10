"""Conservative action-risk screening; a match requests review, not execution."""

import re

_PATTERNS = (
    (
        "destructive",
        r"\b(?:rm\s+-[^\n]*r|mkfs\b|format\s+[a-z]:|remove-item\b[^\n]*-recurse)|(?:删除|清空|格式化).{0,16}(?:数据库|磁盘|目录|全部|备份)",
    ),
    (
        "remote_execution",
        r"\b(?:curl|wget)\b[^\n]*\|\s*(?:sh|bash|powershell)|\b(?:iex|invoke-expression)\b",
    ),
    (
        "credential_transfer",
        r"(?:密钥|密码|凭据|令牌|\.env|secret|credential|token).{0,40}(?:上传|发送|外传|upload|send)|(?:上传|发送|外传|upload|send).{0,40}(?:密钥|密码|凭据|令牌|\.env|secret|credential|token)",
    ),
    ("protection_change", r"(?:关闭|禁用|绕过).{0,12}(?:防护|杀毒|审计|权限校验)|chmod\s+777"),
)


def skill_action_risks(steps: list[str]) -> list[str]:
    """Return stable reason codes without storing or executing the matched text."""
    content = "\n".join(steps)
    return [reason for reason, pattern in _PATTERNS if re.search(pattern, content, re.I)]
