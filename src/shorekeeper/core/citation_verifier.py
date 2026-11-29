from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from shorekeeper.core.events.bus import EventBus
from shorekeeper.core.llm.base import LLMProvider
from shorekeeper.core.retrieval.base import EvidenceItem

_FENCED_CODE = re.compile(r"```[\s\S]*?```|~~~[\s\S]*?~~~")
_INLINE_CODE = re.compile(r"`[^`\n]+`")
_STRICT_CITE_TOKEN = re.compile(r"\[(E)(\d+)\]")
_LEGACY_CITE_TOKEN = re.compile(r"(?<![A-Za-z0-9_.])\[(E?)(\d+)\]")
_SENTENCE_SPLIT = re.compile(r"(?<=[。！？.!?\n])\s*")
_LIST_PREFIX = re.compile(r"(?m)^\s*(?:\d+[.)、]|[-*])\s+")
_CODE_SYMBOL = re.compile(r"\b(?:[A-Za-z]+_[A-Za-z0-9_]+|[a-z]+[A-Z][A-Za-z0-9]*)\b")


# 移除 Markdown 代码块与行内代码，避免把数组下标 arr[1] 误判为证据引用。
def strip_code_regions(text: str) -> str:
    cleaned = _FENCED_CODE.sub(" ", text)
    return _INLINE_CODE.sub(" ", cleaned)


# 从回答正文抽取引用标签列表（allow_legacy_numeric=False 时仅识别 [E1] 避免误伤 [1]/arr[0]）。
def extract_citations(
    answer: str, *, allow_legacy_numeric: bool = True,
) -> list[tuple[str, int]]:
    plain = strip_code_regions(answer)
    pattern = _LEGACY_CITE_TOKEN if allow_legacy_numeric else _STRICT_CITE_TOKEN
    seen: set[int] = set()
    extracted: list[tuple[str, int]] = []
    for prefix, raw_num in pattern.findall(plain):
        num = int(raw_num)
        if num in seen:
            continue
        seen.add(num)
        label = f"E{num}" if prefix else str(num)
        extracted.append((label, num))
    return extracted


@dataclass(frozen=True)
class VerificationResult:
    ok: bool
    issues: list[str] = field(default_factory=list)
    cited_indices: list[int] = field(default_factory=list)
    unverified_sentences: list[str] = field(default_factory=list)


class CitationVerifier:
    # 执行台账编号校验和基于原文片段的轻量语义支撑核对。
    def __init__(
        self,
        *,
        semantic_check: bool = True,
        llm_judge: LLMProvider | None = None,
    ) -> None:
        self._semantic_check = semantic_check
        self._llm_judge = llm_judge

    # 校验回答中的每个引用是否有效、未失效，并核对核心断言是否受片段支撑。
    async def verify(
        self,
        answer: str,
        items: list[EvidenceItem],
        *,
        resolve_item: Callable[[EvidenceItem], bool] | None = None,
        require_citation_when_available: bool = False,
    ) -> VerificationResult:
        citations = extract_citations(answer, allow_legacy_numeric=False)
        issues: list[str] = []
        valid_indices: list[int] = []
        unverified_sentences: list[str] = []

        for label, num in citations:
            if num < 1 or num > len(items):
                issues.append(f"引用 [{label}] 超出本轮已核验证据范围（共 {len(items)} 条）。")
                continue
            item = items[num - 1]
            if resolve_item is not None and not resolve_item(item):
                issues.append(f"引用 [{label}] 对应的来源（{item.title}）已修改或删除，无法核验。")
                continue
            valid_indices.append(num)

        if require_citation_when_available and items and not citations:
            issues.append("已检索到有效资料但回答未附上任何 [Ek] 来源标注。")

        if self._semantic_check and valid_indices and not issues:
            plain = strip_code_regions(answer)
            for sentence in _SENTENCE_SPLIT.split(plain):
                sent = sentence.strip()
                if not sent:
                    continue
                sent_cites = _STRICT_CITE_TOKEN.findall(sent)
                if not sent_cites:
                    continue
                if self._llm_judge is not None:
                    supported = await self._check_with_llm(sent, sent_cites, items)
                else:
                    supported = self._check_deterministic(sent, sent_cites, items)
                if not supported:
                    unverified_sentences.append(sent)
            if unverified_sentences:
                issues.append(
                    "部分带引用的断言在对应片段中找不到支撑依据："
                    + "；".join(s[:60] for s in unverified_sentences[:2])
                )

        return VerificationResult(
            ok=not issues,
            issues=issues,
            cited_indices=valid_indices,
            unverified_sentences=unverified_sentences,
        )

    # 确定性启发核对：排除列表编号前缀后要求核心数值全部出现在对应引用片段中，并核对显式代码符号。
    @staticmethod
    def _check_deterministic(
        sentence: str,
        sent_cites: list[tuple[str, str]],
        items: list[EvidenceItem],
    ) -> bool:
        cited_text = "\n".join(
            f"{items[int(num) - 1].title} {items[int(num) - 1].locator} "
            f"{items[int(num) - 1].snippet}"
            for _, num in sent_cites
            if 1 <= int(num) <= len(items)
        ).casefold()
        if not cited_text.strip():
            return False
        cleaned = _STRICT_CITE_TOKEN.sub("", _LIST_PREFIX.sub("", sentence))
        numbers = re.findall(r"(?<![A-Za-z0-9_])\d+(?:\.\d+)?(?![A-Za-z0-9_])", cleaned)
        if numbers and not all(n in cited_text for n in numbers):
            return False
        symbols = _CODE_SYMBOL.findall(cleaned)
        if symbols and not all(sym.casefold() in cited_text for sym in symbols):
            return False
        return True

    # 可选轻量模型语义蕴含判定（SUPPORTED / UNSUPPORTED）。
    async def _check_with_llm(
        self,
        sentence: str,
        sent_cites: list[tuple[str, str]],
        items: list[EvidenceItem],
    ) -> bool:
        assert self._llm_judge is not None
        evidence_text = "\n".join(
            f"[E{num}] {items[int(num) - 1].snippet}"
            for _, num in sent_cites
            if 1 <= int(num) <= len(items)
        )
        prompt = (
            f"Claim: {sentence}\nEvidence:\n{evidence_text}\n"
            'Return JSON {"supported": true/false}.'
        )
        try:
            resp = await self._llm_judge.chat(
                [{"role": "user", "content": prompt}],
                [],
                EventBus(),
                "citation-verify",
                step=0,
                system="You verify whether cited evidence supports the claim. Return JSON only.",
            )
            data = json.loads(resp.text.strip())
            return bool(data.get("supported", True))
        except Exception:
            return self._check_deterministic(sentence, sent_cites, items)
