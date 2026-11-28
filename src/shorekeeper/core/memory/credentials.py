import os
import re

_CREDENTIAL_NAME = re.compile(r"API_KEY|TOKEN|SECRET|PASSWORD|PASSWD|PRIVATE_KEY|CREDENTIAL", re.I)
_CREDENTIAL_VALUE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"\b(?:sk-(?:ant-)?|gh[pousr]_|xox[baprs]-|AKIA)[\w-]{12,}|"
    r"\b(?:[\w-]*(?:api[_-]?key|token|secret|password|passwd|credential)|"
    r"authorization|cookie)['\"]?\s*[:=]\s*\S+|"
    r"(?:密码|密钥|令牌|口令|凭证)\s*[:：=]\s*\S+|"
    r"\b(?:bearer|basic)\s+[A-Za-z0-9_/+=.-]{12,}|"
    r"://[^\s:/]+:[^\s@/]+@",
    re.I,
)


# 识别常见凭证格式和当前环境中已配置的凭证值。
def has_credential(text: str) -> bool:
    return bool(_CREDENTIAL_VALUE.search(text)) or any(
        len(value) >= 8 and value in text
        for key, value in os.environ.items()
        if _CREDENTIAL_NAME.search(key)
    )
