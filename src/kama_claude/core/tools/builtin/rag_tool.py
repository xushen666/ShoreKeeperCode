from kama_claude.core.evidence import EvidenceRun
from kama_claude.core.tools.builtin.evidence_search import EvidenceSearchTool


class KnowledgeSearchTool(EvidenceSearchTool):
    # 注册允许查询已导入资料的工具。
    def __init__(self, run: EvidenceRun) -> None:
        super().__init__(run, "knowledge")
