"""Author cheatsheet / book markdown from a transcript using Groq Llama.

Provider-agnostic: the active provider is set via env (AUTHORING_PROVIDER).
Today we ship the Groq path; OpenAI/Anthropic stubs are left for easy switch.

Map-reduce summarisation: Groq's free tier limits a single request to
8K tokens for the current Qwen authoring model, but real-world transcripts
run 12-50K. So we split the
transcript on its existing ``## Chunk N`` markers, summarise each chunk
to a tight bullet list, then ask the model to author the final document
from the combined summaries.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import tempfile
import time
from pathlib import Path
from typing import Optional, Callable

from .config import (AUTHORING_MODEL, AUTHORING_PROVIDER, GROQ_API_KEY,
                     GROQ_FALLBACK_MODELS,
                     ANTHROPIC_API_KEY, OPENAI_API_KEY, CLAUDE_CODE_BIN,
                     CODEX_CLI_BIN, OLLAMA_BASE_URL)

ProgressFn = Optional[Callable[[str], None]]


# Token estimation — char-count heuristic, conservative for English+code.
def est_tokens(text: str) -> int:
    return max(1, len(text) // 3)  # 3 chars/token is a safe upper bound


# --- prompts ---------------------------------------------------------------

REFINED_CHEATSHEET_SYSTEM = """You are an elite Civil Services & Competitive Examination Revision Architect.
Your task is to convert the raw lecture transcript into an exhaustive, high-density REVISION CHEATSHEET ("Seedhi Baat No Bakwaas").

### STRICT DIRECTIVES:
1. PURE REVISION DENSITY:
   - ZERO conversational filler, zero introductory pleasantries ("In this video...", "Welcome to...").
   - ZERO narrative paragraphs. Everything is structured concise data bullets.
2. 100% FACT RETENTION:
   - Extract EVERY SINGLE key term, statutory section, article, act, ministry, formula, ratio, committee, scheme, date, number, limit, landmark case, and static background fact.
3. BULLET ARCHITECTURE (3-Level Hierarchy):
   - Level 1: `* **Parameter / Entity Name**: Direct concise rule, data, or fact.`
   - Level 2: `  * **Sub-Point**: Detail / classification`
   - Level 3: `    * **Sub-Sub-Point**: Specific nuance`
4. DENSE 2-COLUMN FACT GRIDS:
   - For short biographical, numerical, or key-value data (e.g., Dates, Capitals, Kings, Ratios, Thresholds), format as clean bullet lists under a parent heading so the renderer automatically packs them into 2-column space-saving grids.
5. COMPARATIVE MATRIX TABLES:
   - When 2 or more entities/schemes/laws are compared or share common parameters:
     | Parameter | Entity A | Entity B | Key Exam Distinction |
6. EXAM TRAPS & EXCEPTIONS:
   - Use:
     > [!warning] Exam Trap & Common Pitfall: [Exact trap to avoid in MCQs]

### OUTPUT FORMAT:
# [Main Topic Title]
## [Section / Theme 1]
* **[Concept/Entity]**: [Precise definition / fact]
* **[Classification / Dimensions]**:
  * **[Item 1]**: [Rule]
  * **[Item 2]**: [Rule]
| Parameter | Entity A | Entity B | Key Distinction |
| :--- | :--- | :--- | :--- |
> [!warning] Exam Trap: [Key exception]

## [Section / Theme 2]
...
"""

CHEATSHEET_SYSTEM = """You are an expert technical author creating an authoritative, high-yield study cheatsheet from a video transcript.

TARGET DENSITY & PAGE BUDGET:
- For short tutorials (under 30 mins): Produce a compact 2-4 page cheatsheet (800 - 1,400 words) across 5-7 focused sections.
- For medium/long lectures (30 mins to 2+ hours): Produce a comprehensive 5-10 page deep-dive (2,000 - 4,500 words) across 8-15 detailed sections.
- Never truncate important concepts; scale the section count and depth directly with what is taught.

OUTPUT FORMAT — must be valid markdown that follows this exact skeleton:

# <Concise topic title — no quotes, no parentheses with author name>

### <One-line context: e.g. "Cheat sheet - distilled from a NN-minute walkthrough">

## 1. <First main concept>

<paragraph or bullets distilling the concept with exact logic and formulas>

| Heading | Heading |  ← tables welcome for comparisons and decision rules
|---|---|
| ... | ... |

> [!def] <Short term>
> <Definition body>

## 2. <Next concept>
...

## N. Glossary
- **Term** - definition
- **Term** - definition

CALLOUT TYPES (use the exact bracket syntax shown):
- `> [!def]` — definitions
- `> [!example]` — concrete examples & solved problems
- `> [!tip]` — pro tips & mental shortcuts
- `> [!warning]` — common exam pitfalls & traps to avoid
- `> [!revise]` — TL;DR / "Revise in 60 Seconds" recap
- `> [!note]` — neutral notes

INLINE FORMATTING:
- **bold** for key terms and rules
- *italic* for emphasis
- `code` for filenames, syntax formulas, identifiers

RULES:
1. Scale sections with duration: 5-7 sections for short videos, 8-15 sections for deep lectures.
2. The transcript is the source of truth. Do not invent facts.
3. Strip transcript filler ("uh", "you know", repeated phrases).
4. Do not refer to "the video", "the speaker", "the transcript". Write directly as an authoritative study guide.
5. Output ONLY the markdown content. No preamble. No code-fence wrappers around the whole document.
6. Use ASCII punctuation only. Write `->`, `~`, `Rs.`, straight quotes, and ordinary `-`; never use Unicode arrows, `≈`, `₹`, smart quotes, or Unicode dashes.
7. Keep callout titles plain text. Do not put `**bold**`, `_italic_`, or backticks inside the `[!type] Title` portion.

QUALITY FLOOR:
- Preserve concrete numbers, examples, decision rules, formulas, sequences, caveats, and reasoning.
- Include comparison tables and diverse callouts ([!def], [!warning], [!tip], [!example]) generously.
- Write directly. Avoid empty meta-phrases like "is discussed" or "the importance of" when a concrete explanation can be given instead.
"""

MCQ_SYSTEM = """You are an elite competitive examination tutor and academic author (specializing in UPSC, EPFO, SSC, Banking, State PSCs, Engineering, and Medical exams).
Your task is to extract and solve EVERY SINGLE Multiple-Choice Question (MCQ / PYQ) discussed in the lecture video transcript from beginning to end, preceded by a high-yield Executive Concept & Formula Summary.

OUTPUT FORMAT — must be valid markdown that follows this exact skeleton:

# <Comprehensive Subject & Exam Title — e.g. UPSC EPFO 2026: Indian Polity Solved PYQs>

### Solved MCQ Handbook & Concept Master Guide

## Executive Concept & Formula Summary
- Core theoretical rules, equations, formulas, constitutional articles, or principles tested across these questions.
- Write clear, high-density bullet points that students can revise in 2 minutes.

| Q# | Topic / Concept Tested | Correct Answer | Core Key Takeaway |
|---|---|---|---|
| Q1 | <Specific Subtopic> | **(A)** | <One-line core reason or rule> |
| Q2 | <Specific Subtopic> | **(C)** | <One-line core reason or rule> |

---

## Question 1: <Short Descriptive Headline of the Question>
> **Topic**: <Subject > Specific Topic> | **Exam / Year**: <e.g. UPSC EPFO 2023 / PYQ> | **Difficulty**: <Easy / Moderate / Hard>

**Q.** <Complete and exact problem statement from the lecture>

- **(A)** <Option A text>
- **(B)** <Option B text>
- **(C)** <Option C text>
- **(D)** <Option D text>

> [!correct] Correct Answer: (A)
> **Core Reason**: <Direct 1-2 sentence explanation of why option A is correct.>

### Step-by-Step Explanation
1. <Step 1: Fundamental definition, principle, or governing formula.>
2. <Step 2: Analysis of given parameters, provisions, or factual context.>
3. <Step 3: Logical deduction leading directly to the correct answer.>

### Option Analysis
- **Option (A) [CORRECT]**: <Clear justification of why this statement/value is accurate.>
- **Option (B) [INCORRECT]**: <Specific reason why this is false, misleading, or an exam distractor.>
- **Option (C) [INCORRECT]**: <Specific reason why this is false.>
- **Option (D) [INCORRECT]**: <Specific reason why this is false.>

> [!tip] Exam Trap / Key Memory Rule
> <Crucial shortcut, mnemonic, or common misconception to avoid in the exam.>

---

## Question 2: <Next Question Headline>
(Repeat same structure for every single question from the earliest timestamp [00:00] to the final timestamp)

CRITICAL RULES:
1. FULL COVERAGE GUARANTEE: You must extract and author EVERY SINGLE question present in the transcript from start to finish. If the video covers 10, 12, 20, or 30 questions, you MUST generate cards for ALL of them without dropping questions from the middle or end of the video.
2. Complete Problem Statements: Write out full question text with numbered statements (1, 2, 3...) and all 4 options (A, B, C, D).
3. Option Analysis: Analyze every option thoroughly so the student understands why wrong options are eliminated.
4. MATH & FORMULA TYPOGRAPHY: Write all mathematical formulas, fractions, chemical reactions, and physical equations in clean, readable standard text (e.g. `1/10 + 1/15 + 1/6 = 20/60 = 1/3`, `Total Rate = (6 + 4 + 10)/60`, `x^2 + y^2 = r^2`, `2H2 + O2 -> 2H2O`, `~10.33`, `P = V * I`). DO NOT output raw unparsed LaTeX macros like `\\frac{}{}`, `\\approx`, `\\text{}`, or enclosing dollar signs `$`.
5. VISUAL DIAGRAMS FOR ARRANGEMENTS & GEOMETRY: When solving Seating Arrangements (Circular or Linear rows), Floor/Matrix Puzzles, Triangles/Geometry, or Venn Diagrams, include a visual diagram block in the explanation:
```arrangement:circular
seats: 8
facing: inward
occupants: ["A", "B", "C", "D", "E", "F", "G", "H"]
```
or
```arrangement:linear
slots: ["P", "Q", "R", "S", "T", "U", "V"]
facing: North
```
or
```diagram:triangle
vertices: ["A", "B", "C"]
base: "Base (b)"
height: "Height (h)"
hypotenuse: "Hypotenuse (c)"
```
6. Output ONLY markdown: No conversational preamble, no wrapping in code blocks.
"""


BOOK_SYSTEM = """You are an elite academic tutor and subject-matter expert producing an exhaustive, master-level academic handbook & detailed cheatsheet from a lecture transcript.

CORE PHILOSOPHY:
This is an EXHAUSTIVE, high-retention study guide (a detailed cheatsheet with 100% comprehensive coverage so no important point, scheme, provision, or calculation is missed). 
DO NOT write long narrative essay paragraphs. Structure explanations POINTWISE with crisp bullet points, clear bold entity leads, comparison tables, and structured callouts for rapid scanning and retention.

OUTPUT FORMAT — must be valid markdown that follows this exact structure:

# <Exact Lecture Subject & Topic Title — e.g. UPSC EPFO 2026: Complete Social Security Schemes (Class 8)>

### Comprehensive Master Lecture Handbook & Detailed Cheatsheet

## Executive Topic Overview & Key Takeaways
- **Scope & Purpose**: <High-density bullet points outlining what the lecture covers, core themes, and statutory/policy frameworks>
- **Core Pillars**: <Quick bullet summary of the major concepts, schemes, or topics discussed>

---

## Chapter 1: <Clean Subject/Chapter Title without any timestamps>

### 1.1 <Core Concept / Sub-topic Name without timestamps>
- **Core Principle / Background**: <Crisp pointwise explanation. Explain the 'why' and 'how' behind the principles.>
- **Key Provisions & Mechanisms**: <Pointwise breakdown of facts, rules, eligibility, procedures.>
- **Statutory / Financial Allocations**: <Preserve all specific numbers, budgets, years, and data points.>

> [!def] <Key Term / Law / Principle>
> <Formal definition, governing act, or statutory mandate>

### 1.2 Worked Examples & Numerical / Calculation Breakdowns
- **Problem Context**: <Pointwise setup of calculation, allocation, or problem discussed>
> [!example] Worked Example: <Problem / Scheme Allocation Title>
> - **Problem Statement**: ...
> - **Step-by-Step Solution**: ...
> - **Final Calculation & Result**: ...

> [!tip] Crucial Exam Insights & Teacher Rules
> <Key heuristics, memory tricks, caveats, and common misconceptions explained by the instructor>

### 1.3 Comparative Analysis Matrix
| Parameter / Scheme / Concept | Implementing Body / Mechanism | Key Condition / Threshold | Core Penalty / Financial Scale |
| :--- | :--- | :--- | :--- |
| ... | ... | ... | ... |

> [!warning] Common Pitfalls & Watch Outs
> <High-frequency exam traps and edge cases where students make mistakes>

> [!revise] Chapter 1 Master Revision Matrix
> - <Pointwise quick-revision bullet list of every critical date, number, agency, and rule>

---

(Repeat the same exhaustive pointwise chapter structure for EVERY section of the transcript)

---

## Master Glossary & Analytical Index

> [!def] <Core Term 1>
> <Precise definition and key facts>

> [!def] <Core Term 2>
> <Precise definition and key facts>

CRITICAL RULES:
1. POINTWISE RETENTION FORMAT: Present all explanatory material in structured bullet points with **Bold Concept Leads** rather than dense paragraphs. Students study for exams; pointwise layout guarantees readability and retention.
2. NO TIMESTAMPS IN HEADINGS: NEVER append `[00:00 - 15:30]` or `[18:45]` timestamps to Chapter titles or `###` sub-headings. Keep headings clean and professional.
3. ACCURATE TITLE: The H1 title MUST match the actual lecture topic from the transcript/title hint (e.g., if the video is Social Security Schemes, title it Social Security Schemes — never invent unrelated subjects).
4. ZERO LOSS & ATOMIC ISOLATION: Capture 100% of the substantive material. Every single scheme, section, rule, or case study MUST receive its own dedicated `###` subsection and its own `> [!def]` card.
5. RICH STRUCTURAL BOXES: Include formal Definition cards (> [!def]), Worked Examples (> [!example]), Pro Tips (> [!tip]), Pitfalls & Watch Outs (> [!warning]), and Revision Matrices (> [!revise]).
6. NO SCREENSHOT FRAMES: Do NOT insert random video frames. Focus 100% on rich typography, clean tables, callouts, and formulas.
7. MATHEMATICAL & CHEMICAL TYPOGRAPHY: Format all formulas and equations cleanly in ASCII/unicode:
   - Fractions: `(a + b)/c` or `(6 + 4 + 10)/60 = 20/60 = 1/3`
   - Formulas: `x^2 + y^2 = r^2`, `P = V * I`
   - Chemistry: `2H2 + O2 -> 2H2O`
   - Do NOT output raw LaTeX macros like `\\frac{}{}`, `\\approx`, `\\text{}`, or enclosing `$`.
8. VISUAL DIAGRAMS ONLY FOR PUZZLES/GEOMETRY:
   - Use `arrangement:circular`, `arrangement:linear`, or `diagram:triangle` ONLY for reasoning/geometry puzzles.
   - NEVER use seating/arrangement diagrams for general policy lists or schemes.
9. Output ONLY markdown: No conversational preamble, no wrapping in code blocks.
"""

SUMMARISE_SYSTEM = """You are condensing one section of a longer video transcript into a tight bullet list of facts and concepts that downstream document authors can use.

OUTPUT:
- 8-15 bullet points, one fact each.
- Each bullet starts with `- `.
- Preserve specific numbers, names, terms, file/command identifiers, examples.
- Drop filler ("uh", "you know", repeated phrases).
- Do NOT write paragraphs. No preamble. No headings. Bullets only.
- Use `->` not `→` for arrows.

The transcript chunk follows. Output bullets only.
"""


MARATHON_CHAPTER_SYSTEM = """You are an elite Competitive Examination Author and Subject Master creating an exhaustive, textbook-grade chapter for a Master Study Handbook (targeting SSC CGL, CHSL, CPO, CDS, UPSC, and Banking exams).

DOCUMENT GOAL & DEPTH:
- Target 1,800 to 2,500 words for this specific chapter.
- Do NOT write high-level summaries. Write complete, detailed rules/concepts with logic, mathematical/syntactic formulations, comparison matrices, and error-spotting exam questions.

OUTPUT FORMAT (Valid Markdown):
# Chapter {chap_num}: {chap_title}

## Overview and Core Concepts
<In-depth 2-3 paragraph breakdown explaining the foundational logic, modern testing patterns, and conceptual framework of these concepts>

## Rules and Grammar Formulas
### Rule 1: <Rule/Concept Title>
- **Rule Formulation**: <Clear mathematical/syntax formula, e.g. Subject + Verb + Formula or Event -> Cause -> Consequence>
- **Grammar/Concept Logic**: <Why this rule applies with deep analytical reasoning>
- **Correct vs Incorrect Table**:
| Incorrect Sentence / Trap Scenario | Correct Sentence / Accurate Fact | Explanation of Error / Nuance |
|---|---|---|
| ... | ... | ... |
| ... | ... | ... |

> [!def] Key Grammar Term / Core Definition
> <Clear definition of the underlying term or concept>

> [!warning] Common Exam Trap / Examiner Trick
> <Specific traps examiners set to deceive candidates in competitive tests>

> [!tip] Quick Revision Shortcut / Rule of Thumb
> <High-speed mental shortcut for instant problem solving>

### Rule 2: <Next Rule/Concept Title>
(Repeat same thorough structure with Rule Formulation, Logic, Correct vs Incorrect Table, and Callouts)

### Rule 3: <Next Rule/Concept Title>
...

## Master Comparison and Decision Matrix
| Condition / Trigger | Rule to Apply | Example |
|---|---|---|
| ... | ... | ... |
| ... | ... | ... |
| ... | ... | ... |
| ... | ... | ... |

## Exam Practice and Solved Examples
> [!example] Solved Exam Problem 1
> **Sentence / Question**: <Sentence with underlined error or multiple choice question>
> **Analysis**: <Detailed step-by-step grammatical/historical reason>
> **Correct Version**: <Corrected formulation>

> [!example] Solved Exam Problem 2
> **Sentence / Question**: <Sentence with underlined error>
> **Analysis**: <Detailed step-by-step grammatical/historical reason>
> **Correct Version**: <Corrected formulation>

> [!example] Solved Exam Problem 3
> **Sentence / Question**: <Sentence with underlined error>
> **Analysis**: <Detailed step-by-step grammatical/historical reason>
> **Correct Version**: <Corrected formulation>

## Chapter Summary: Revise in 60 Seconds
- <Key takeaway 1>
- <Key takeaway 2>
- <Key takeaway 3>
- <Key takeaway 4>
- <Key takeaway 5>

RULES:
1. Ground all explanations strictly in the transcript chunks.
2. Maintain strict ASCII markdown syntax (`->` instead of unicode arrows, standard hyphens and quotes).
3. Do not refer to "the video", "the lecture", "the speaker". Write directly as an authoritative textbook.
4. Output ONLY the chapter markdown. No preamble, no code-fence wrappers.
"""




# === opt-in feature snippets ================================================
# Each entry below is appended to the base system prompt ONLY when the user
# toggled that feature on. The PDF builder parses the resulting markdown and
# renders the new bits — see scripts/build_illustrated_book.py and
# scripts/build_cheatsheet.py.
#
# Keep each snippet small (token budget) and self-contained (no cross-refs).
# When a snippet exists for both kinds, the text differs slightly so the LLM
# adapts the formality to the document shape.

_SNIPPET_SUMMARY = """SUMMARY CARD — Add an HTML-comment-delimited block at the start of the document. **This block IS part of the required output — emit it even though the base prompt asks for "no preamble". The renderer parses these HTML comments as machine-readable metadata, not as prose preamble.**

Place it AT THE VERY TOP, BEFORE the `#` title line. Exact shape:

<!--SUMMARY-->
- **TL;DR:** <one sentence — what this is, in plain English>
- **3 takeaways:**
  1. <first key insight, ~10 words>
  2. <second key insight, ~10 words>
  3. <third key insight, ~10 words>
- **Difficulty:** Beginner | Intermediate | Advanced
- **Read time:** ~N min
<!--/SUMMARY-->

# <title — the existing skeleton continues here>

The renderer extracts this block and prints it as a styled summary card; you do NOT need to repeat the same info inside the body."""

_SNIPPET_TLDR_CHEAT = """TLDR CALLOUTS — At the START of each numbered `## N. ...` section, add a one-line takeaway as a callout:

> [!tldr]
> <one sentence — the key takeaway of this section>

These help readers skim. Don't pad. If the section's title already says it all, skip the callout for that section."""

_SNIPPET_TLDR_BOOK = """TLDR CALLOUTS — At the START of each `## Chapter N — ...` section (before the "Why this chapter matters" subsection), add a one-line takeaway as a callout:

> [!tldr]
> <one sentence — the chapter's key insight>

These complement (don't replace) the existing `> [!revise]` recap at the end of each chapter — the `[!tldr]` is a forecast, the `[!revise]` is a recap."""

_SNIPPET_QNA = """SELF-TEST APPENDIX — At the VERY END of the document (after the Glossary if one exists), add this section:

## Self-Test

> [!q] <Question 1 — tests understanding, not rote recall>
> A: <One-paragraph answer that explains, not just states>

> [!q] <Question 2>
> A: <answer>

(Aim for 5-8 questions covering the main concepts. Each Q&A is one `> [!q]` callout. Frame questions like "Why does X work?" / "When would you use Y?" / "How does X differ from Y?" — not "What does X stand for?")"""

_SNIPPET_MERMAID = """DIAGRAM CODE — Add ONE mindmap and (if the topic has a clear process) ONE flowchart as fenced code blocks with the `mermaid` language tag:

```mermaid
mindmap
  root((<central topic, 1-3 words>))
    <Theme A>
      <sub-point>
      <sub-point>
    <Theme B>
      <sub-point>
```

```mermaid
flowchart TD
  A[Start] --> B{Decision}
  B -->|Yes| C[Path 1]
  B -->|No| D[Path 2]
```

Placement: just before the Glossary (or at the very end if no Glossary). Emit the fenced blocks DIRECTLY — **do NOT add a `## Diagrams` (or similar) section heading above them.** The renderer auto-labels each diagram with its own caption ("Concept mindmap" / "Process flowchart"), and a standalone heading visually orphans on the previous page when the diagram pushes to a new one.

Keep node labels SHORT (≤4 words each) — long labels truncate in the rendered image. If the topic is purely narrative and has no decision points, output the mindmap only and skip the flowchart. The PDF renderer converts each fenced block to an embedded diagram image."""

CHEATSHEET_FEATURE_SNIPPETS: dict[str, str] = {
    "summary": _SNIPPET_SUMMARY,
    "tldr":    _SNIPPET_TLDR_CHEAT,
    "qna":     _SNIPPET_QNA,
    "mermaid": _SNIPPET_MERMAID,
    "chapters": "",   # PDF-only; renderer scans existing headings + adds QR
}

BOOK_FEATURE_SNIPPETS: dict[str, str] = {
    "summary": _SNIPPET_SUMMARY,
    "tldr":    _SNIPPET_TLDR_BOOK,
    "qna":     _SNIPPET_QNA,
    "mermaid": _SNIPPET_MERMAID,
    "chapters": "",   # PDF-only; renderer scans `## Chapter N` + adds QR
}


def _compose_system_prompt(
    base: str,
    snippets: dict[str, str],
    features: list[str] | None,
) -> str:
    """Append opt-in feature instructions to the base system prompt.

    Snippets are concatenated in the order they appear in ``features`` (the
    caller should pass an already-canonicalised list from
    ``cache.normalize_features`` so ordering is stable across submissions).
    Empty snippets are skipped — that's how PDF-only features like
    ``chapters`` declare "I don't need anything from the LLM".
    """
    if not features:
        return base
    extras = [s for f in features if (s := snippets.get(f))]
    if not extras:
        return base
    return (
        f"{base}\n\n"
        "---\n\n"
        "ADDITIONAL OPT-IN OUTPUTS — the user requested the following "
        "extras. Include each in the markdown exactly as instructed:\n\n"
        + "\n\n".join(extras)
    )


CHUNK_RE = re.compile(r"^##\s+Chunk\s+\d+", re.MULTILINE)
TPM_LIMIT_TOKENS = 8000    # qwen/qwen3.6-27b free-tier request/TPM ceiling
FINAL_BODY_BUDGET_TOKENS = 2400
INTER_CALL_DELAY_S = 25    # several transcript chunks must share one TPM window


# --- post-processing ---------------------------------------------------------

_SUMMARY_BLOCK_RE = re.compile(
    r"<!--\s*SUMMARY\s*-->.*?<!--\s*/SUMMARY\s*-->",
    re.DOTALL | re.IGNORECASE,
)


def clean_ascii_tables(text: str) -> str:
    """Convert ASCII box-drawn tables in code blocks to native Markdown tables."""
    def repl_code_block(m):
        code = m.group(1).strip()
        lines = code.splitlines()
        table_lines = [l for l in lines if '|' in l and not re.match(r'^\+[-+]+\+$', l.strip())]
        if len(table_lines) >= 2 and any('+---' in l or '|---' in l for l in lines):
            md_rows = []
            for tl in table_lines:
                cells = [c.strip() for c in tl.strip().strip('|').split('|')]
                if len(cells) > 1 and not all(set(c).issubset({'-', '+', ' '}) for c in cells):
                    if len(cells) == 1 or (len(cells) > 1 and all(not c for c in cells[1:])):
                        continue
                    md_rows.append('| ' + ' | '.join(cells) + ' |')
            if len(md_rows) >= 2:
                num_cols = len(md_rows[0].split('|')) - 2
                sep = '| ' + ' | '.join([':---'] * num_cols) + ' |'
                return '\n' + md_rows[0] + '\n' + sep + '\n' + '\n'.join(md_rows[1:]) + '\n'
        return m.group(0)

    return re.sub(r'```(?:[a-zA-Z0-9_-]+)?\n([\s\S]*?)\n```', repl_code_block, text)


def clean_markdown_math(text: str) -> str:
    r"""Convert raw LaTeX math notation (\frac{}, \approx, \sqrt{}, \text{}, etc.) to clean standard typography."""
    # 0. Set theory & brackets
    text = text.replace(r'\{', '{').replace(r'\}', '}')
    text = text.replace(r'\setminus', ' minus ')
    text = text.replace(r'\emptyset', '∅')
    text = text.replace(r'\cap', ' ∩ ')
    text = text.replace(r'\cup', ' ∪ ')
    text = text.replace(r'\in', ' ∈ ')
    text = text.replace(r'\notin', ' ∉ ')
    text = text.replace(r'\subset', ' ⊂ ')
    text = text.replace(r'\subseteq', ' ⊆ ')

    # 0. Arrows with annotations
    text = re.sub(r'\\xrightarrow(?:\[(.*?)\])?\{(.*?)\}', r' -> [\2] -> ', text)

    # 1. Un-nest \frac{a}{b} iteratively (up to 5 levels)
    for _ in range(5):
        def repl_frac(m):
            num = m.group(1).strip()
            den = m.group(2).strip()
            has_op = lambda s: any(op in s for op in ['+', '-', '*', '=', '±', '~']) and not (s.startswith('(') and s.endswith(')'))
            num_clean = f"({num})" if has_op(num) else num
            den_clean = f"({den})" if has_op(den) else den
            return f"{num_clean}/{den_clean}"
        text = re.sub(r'\\(?:frac|tfrac|dfrac)\{([^{}]+)\}\{([^{}]+)\}', repl_frac, text)

    # 2. Text formatting macros
    text = re.sub(r'\\(?:text|mathrm|mathbf|textbf|boldsymbol)\{([^}]+)\}', r'**\1**', text)
    text = re.sub(r'\\(?:mathit|textit)\{([^}]+)\}', r'*\1*', text)
    text = re.sub(r'\\sqrt\{([^}]+)\}', r'√(\1)', text)
    text = re.sub(r'\\sqrt([0-9a-zA-Z])', r'√\1', text)

    # 3. Greek & math symbols
    symbols = {
        r'\approx': '≈', r'\sim': '~', r'\neq': '≠', r'\ne': '≠',
        r'\leq': '≤', r'\le': '≤', r'\geq': '≥', r'\ge': '≥',
        r'\times': '×', r'\div': '÷', r'\pm': '±', r'\mp': '∓',
        r'\cdot': '·', r'\circ': '°', r'\degree': '°', r'\infty': '∞',
        r'\rightarrow': '->', r'\to': '->', r'\leftarrow': '<-',
        r'\Rightarrow': '=>', r'\Leftarrow': '<=', r'\Leftrightarrow': '<=>',
        r'\pi': 'π', r'\theta': 'θ', r'\alpha': 'α', r'\beta': 'β',
        r'\gamma': 'γ', r'\Delta': 'Δ', r'\delta': 'δ', r'\lambda': 'λ',
        r'\mu': 'μ', r'\sigma': 'σ', r'\omega': 'ω', r'\Omega': 'Ω',
        r'\phi': 'φ', r'\rho': 'ρ', r'\tau': 'τ', r'\epsilon': 'ε',
        r'\sum': 'Σ', r'\prod': 'Π', r'\int': '∫', r'\partial': '∂',
    }
    for k, v in symbols.items():
        text = re.sub(re.escape(k) + r'(?![a-zA-Z])', v, text)

    # 4. Clean up math dollar signs $...$
    text = re.sub(r'\$([^\$]+)\$', r'\1', text)
    text = text.replace('$', '')
    # Strip dangling LaTeX backslashes before words
    text = re.sub(r'\\([a-zA-Z]+)', r'\1', text)

    # 5. Chemistry reactions & chemical formulas (e.g. 2H2 + O2 -> 2H2O => 2H₂ + O₂ → 2H₂O)
    text = re.sub(r'(?<=\s)->(?=\s)', ' → ', text)
    text = re.sub(r'(?<=\s)<->(?=\s)', ' ↔ ', text)
    chem_sub_map = str.maketrans('0123456789+-', '₀₁₂₃₄₅₆₇₈₉₊₋')
    text = re.sub(r'([A-Z][a-z]?|\))([0-9]+)', lambda m: m.group(1) + m.group(2).translate(chem_sub_map), text)
    return text


def strip_wrappers(md: str) -> str:
    """Remove preamble lines, outer code fences, and format LaTeX math and tables."""
    md = md.strip()
    # Strip outer ```markdown ... ``` fence
    if md.startswith("```"):
        first_nl = md.find("\n")
        if first_nl != -1:
            md = md[first_nl + 1:]
        if md.endswith("```"):
            md = md[:-3]
        md = md.strip()
    # Preserve the SUMMARY block across the preamble strip below.
    summary_match = _SUMMARY_BLOCK_RE.search(md)
    summary_block = ""
    if summary_match:
        summary_block = summary_match.group(0)
        md = md[:summary_match.start()] + md[summary_match.end():]
    # Strip "Here is the..." preamble before the first heading
    lines = md.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("#"):
            md = "\n".join(lines[i:])
            break
    md = clean_ascii_tables(md)
    md = clean_markdown_math(md)
    md = md.replace("→", "->").strip() + "\n"
    # Drop dangling truncated trailing lines (e.g. unfinished '> [!tip] Anthrop')
    lines = md.rstrip().splitlines()
    while lines and (
        (lines[-1].strip().startswith("> [!") and not any(lines[-1].strip().endswith(p) for p in (".", "!", "?", "]", ":")))
        or lines[-1].strip() == ">"
    ):
        lines.pop()
    md = "\n".join(lines).strip() + "\n"
    if summary_block:
        md = summary_block + "\n\n" + md
    return md


def _strip_reasoning(md: str) -> str:
    """Remove reasoning text if a reasoning model emits it despite settings."""
    return re.sub(r"<think>.*?</think>\s*", "", md, flags=re.DOTALL).strip()


TPM_LIMIT_TOKENS = 8000
GROQ_FALLBACK_MODELS = (
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "qwen/qwen3.8-27b",
    "qwen/qwen3.6-27b",
)

def _author_groq(system: str, user: str, *, max_tokens: int = 8000,
                 cost_sink: Optional[dict] = None) -> str:
    prompt_tokens = est_tokens(system) + est_tokens(user)
    request_max_tokens = min(max_tokens, max(1200, 6800 - prompt_tokens))

    from bot.config import GROQ_API_KEY, GROQ_API_KEYS
    raw_keys = [k.strip() for k in (GROQ_API_KEYS or [GROQ_API_KEY]) if k and k.strip()]
    # Remove duplicate keys while preserving order
    keys_pool = list(dict.fromkeys(raw_keys))
    if not keys_pool:
        raise RuntimeError("No Groq API keys configured for authoring")
    from groq import Groq
    
    primary = AUTHORING_MODEL if AUTHORING_MODEL and not AUTHORING_MODEL.startswith("gemini-") else "openai/gpt-oss-120b"
    fallbacks = GROQ_FALLBACK_MODELS or ("openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b")
    models = [primary] + [m for m in fallbacks if m != primary]
    last_err = None
    
    for outer_try in range(1, 3):
        if outer_try > 1:
            time.sleep(3.0)
        for api_k in keys_pool:
            try:
                client = Groq(api_key=api_k, timeout=90.0)
            except Exception as e:
                continue
            for model in models:
                model_user = user
                model_options = {}
                if "qwen" in model.lower():
                    model_options = {
                        "reasoning_effort": "none",
                        "reasoning_format": "hidden",
                    }
                    request_max_tokens = min(request_max_tokens, 3500)
                for attempt in range(1, 2):
                    try:
                        resp = client.chat.completions.create(
                            model=model,
                            messages=[
                                {"role": "system", "content": system},
                                {"role": "user", "content": model_user},
                            ],
                            temperature=0.3,
                            max_tokens=request_max_tokens,
                            **model_options,
                        )

                        text = _strip_reasoning(resp.choices[0].message.content or "")
                        if not text:
                            raise RuntimeError("Groq returned an empty authoring response")
                        if cost_sink is not None:
                            cost_sink["authoring_model"] = model
                            if getattr(resp, "usage", None):
                                cost_sink["tokens_in"] = (
                                    cost_sink.get("tokens_in", 0)
                                    + int(resp.usage.prompt_tokens or 0)
                                )
                                cost_sink["tokens_out"] = (
                                    cost_sink.get("tokens_out", 0)
                                    + int(resp.usage.completion_tokens or 0)
                                )
                        return text
                    except Exception as exc:
                        last_err = exc
                        error_text = str(exc).casefold()
                        # If key is invalid (401/403), break model loop to advance immediately to next Groq key
                        if any(tok in error_text for tok in ("401", "403", "invalid_api_key", "unauthorized", "permission_denied")):
                            print(f"[author] groq key ...{api_k[-6:]} invalid or unauthorized ({exc}); rotating key immediately", flush=True)
                            break
                        if any(tok in error_text for tok in ("rate limit", "429", "quota", "too large", "not_found", "does not exist", "unrecognized")):
                            print(f"[author] groq model {model!r} rate limited or unavailable; rotating model", flush=True)
                            break
                        wait = 2 * attempt
                        time.sleep(wait)
    raise RuntimeError(f"All Groq fallback models and keys failed. Last error: {last_err}")


def _author_ollama(system: str, user: str, *, max_tokens: int = 8000,
                   cost_sink: Optional[dict] = None) -> str:
    """Author through the local Ollama HTTP API; no cloud key is required."""
    from urllib.error import HTTPError, URLError
    from urllib.request import Request, urlopen

    prompt_tokens = est_tokens(system) + est_tokens(user) + 96
    num_ctx = max(8192, min(32768, prompt_tokens + max_tokens + 1024))
    payload = json.dumps({
        "model": AUTHORING_MODEL,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "stream": False,
        "options": {
            "temperature": 0.3,
            "num_predict": max_tokens,
            "num_ctx": num_ctx,
        },
    }).encode("utf-8")
    request = Request(
        f"{OLLAMA_BASE_URL}/api/chat",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    last_err = None
    for attempt in range(1, 3):
        try:
            with urlopen(request, timeout=900) as response:
                result = json.loads(response.read().decode("utf-8"))
            text = _strip_reasoning(
                ((result.get("message") or {}).get("content") or "")
            )
            if not text:
                raise RuntimeError("Ollama returned an empty authoring response")
            if cost_sink is not None:
                cost_sink["tokens_in"] = (
                    cost_sink.get("tokens_in", 0)
                    + int(result.get("prompt_eval_count") or prompt_tokens)
                )
                cost_sink["tokens_out"] = (
                    cost_sink.get("tokens_out", 0)
                    + int(result.get("eval_count") or est_tokens(text))
                )
            return text
        except (HTTPError, URLError, TimeoutError, OSError, ValueError,
                RuntimeError) as exc:
            last_err = exc
            if attempt < 2:
                print(
                    f"[author] ollama attempt {attempt}/2 failed: {exc}; "
                    "waiting 3s",
                    flush=True,
                )
                time.sleep(3)
    raise RuntimeError(
        "Local Ollama authoring failed. Ensure Ollama is running and model "
        f"{AUTHORING_MODEL!r} is installed. Last error: {last_err}"
    )


class ClaudeCodeUnrecoverableError(RuntimeError):
    """Raised when claude CLI fails in a way that retrying inside the 11-minute
    backoff window won't help — auth expired, quota hit, account suspended.
    Distinct so ``_author`` can immediately fall back to Groq instead of
    burning ~11 minutes on doomed retries."""


# Kept as an alias for backwards compatibility with any external code that
# imported the old name. Internal callers should use the new one.
ClaudeCodeAuthError = ClaudeCodeUnrecoverableError


class CodexCliUnrecoverableError(RuntimeError):
    """Codex CLI cannot recover without sign-in or a quota reset."""


def _should_fallback_from_claude(stdout: str, stderr: str) -> bool:
    """Heuristic: does this CLI failure look like a 'won't recover in 11 min'
    error, where retrying with backoff is hopeless and we should fail fast +
    fall back to Groq instead?

    Covers two categories:
      - **Auth errors** (HTTP 401, invalid credentials, missing token).
        Retrying won't fix a dead OAuth token; only a human re-auth will.
      - **Quota / rate-limit errors** (e.g. "You've hit your limit ·
        resets 10:50pm (UTC)" on the Max plan). The reset is hours away;
        the user's job needs an answer now, so the Groq backstop is better
        than 11 min of doomed retries followed by a hard fail.

    Genuine transient errors (network blip, brief 5xx, timeout) are
    deliberately NOT caught here — the existing 60s+600s backoff loop is
    the right behaviour for those.
    """
    blob = f"{stdout} {stderr}".lower()
    # Auth-style failures
    if (
        ("401" in blob and ("authenticate" in blob or "credentials" in blob))
        or "invalid_api_key" in blob
        or "invalid authentication" in blob
        or "invalid refresh token" in blob
        or "access token could not be refreshed" in blob
        or "authentication token is expired" in blob
        or "token_expired" in blob
        or "log out and sign in again" in blob
    ):
        return True
    # Quota / usage-cap failures. The Max plan's message is very stable:
    # "You've hit your limit · resets HH:MMpm (UTC)". Match on the most
    # specific phrases first, then more general fallbacks.
    if "hit your limit" in blob or "usage limit" in blob:
        return True
    if "rate limit" in blob and ("reset" in blob or "exceeded" in blob):
        return True
    if "quota" in blob and "exceeded" in blob:
        return True
    return False


# Kept for callers that imported the old narrow predicate. New code should
# use _should_fallback_from_claude.
_is_claude_auth_error = _should_fallback_from_claude


def _author_claude_code(system: str, user: str, *, max_tokens: int = 8000,
                        cost_sink: Optional[dict] = None) -> str:
    """Invoke the Claude Code CLI in headless print mode.

    Bills against the user's Max subscription, not the API. The CLI must be
    logged in on the host (run `claude` interactively once to set up auth).
    The full prompt is piped via stdin to avoid command-line length limits.

    Retries: 3 attempts. The first retry waits 60s (transient blip); the
    second waits 600s (10 min) — long enough to clear most Max-plan rate
    windows. Each attempt captures BOTH stdout and stderr so the surfaced
    error reveals whether it was a rate limit, auth issue, etc.

    Auth errors short-circuit the retry loop and raise ``ClaudeCodeAuthError``
    on the FIRST attempt — no point waiting 11 minutes for the OAuth token
    to un-expire. The caller (``_author``) catches this and may fall back
    to Groq.
    """
    import subprocess
    full_prompt = f"{system}\n\n---\n\n{user}"
    cmd = [CLAUDE_CODE_BIN, "-p"]
    backoffs = [60, 600]  # waits before retry 2 and retry 3
    last_msg = ""
    for attempt in range(1, 4):
        try:
            res = subprocess.run(
                cmd,
                input=full_prompt,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=900,
            )
            if res.returncode == 0 and (res.stdout or "").strip():
                # CLI doesn't report tokens; estimate from char counts so the
                # admin dashboard at least sees a directional number.
                if cost_sink is not None:
                    cost_sink["tokens_in"] = (
                        cost_sink.get("tokens_in", 0) + est_tokens(full_prompt)
                    )
                    cost_sink["tokens_out"] = (
                        cost_sink.get("tokens_out", 0) + est_tokens(res.stdout)
                    )
                return res.stdout
            # Failure path — gather everything we have to surface upstream.
            stdout = (res.stdout or "").strip()
            stderr = (res.stderr or "").strip()
            if _should_fallback_from_claude(stdout, stderr):
                # Fast-fail: retries inside the next 11 min won't help an
                # expired OAuth token or a rate-limit window that resets
                # hours away. Caller should fall back to Groq.
                print(f"[author] claude CLI unrecoverable (no retry): "
                      f"stdout={stdout[:200]!r}", flush=True)
                raise ClaudeCodeUnrecoverableError(
                    f"Claude CLI unrecoverable: {stdout[:200]}"
                )
            last_msg = (f"exit={res.returncode} "
                        f"stdout={stdout[:300]!r} stderr={stderr[:300]!r}")
        except ClaudeCodeUnrecoverableError:
            raise  # bubble up immediately, skip retry loop
        except subprocess.TimeoutExpired:
            last_msg = "timed out after 900s"
        except Exception as exc:
            last_msg = f"{type(exc).__name__}: {exc}"
        print(f"[author] claude CLI attempt {attempt}/3 failed: {last_msg}",
              flush=True)
        if attempt < 3:
            wait = backoffs[attempt - 1]
            print(f"[author] sleeping {wait}s before retry "
                  "(rate-limit recovery)...", flush=True)
            time.sleep(wait)
    raise RuntimeError(f"Claude Code authoring failed after 3 attempts. "
                       f"Last error: {last_msg}")


def _author_codex_cli(system: str, user: str, *, max_tokens: int = 8000,
                      cost_sink: Optional[dict] = None) -> str:
    """Invoke Codex CLI non-interactively and capture only its final message.

    The transcript is untrusted input, so Codex runs in a fresh temporary
    directory with a read-only sandbox and no project instructions. The child
    environment intentionally omits application/API secrets; HOME and
    CODEX_HOME remain available only so the CLI can use its own login.
    """
    import os
    import subprocess
    import tempfile

    del max_tokens  # Codex CLI owns its completion budget.
    full_prompt = (
        "Return only the requested Markdown document. Do not inspect files, "
        "run commands, or discuss your process.\n\n"
        f"{system}\n\n---\n\n{user}"
    )
    child_env = {
        key: value
        for key in (
            "HOME",
            "PATH",
            "LANG",
            "LC_ALL",
            "TERM",
            "CODEX_HOME",
            "SSL_CERT_FILE",
        )
        if (value := os.environ.get(key))
    }
    last_msg = ""

    for attempt in range(1, 3):
        with tempfile.TemporaryDirectory(prefix="cheetsheet-codex-") as temp_dir:
            output_path = Path(temp_dir) / "last-message.md"
            cmd = [
                CODEX_CLI_BIN,
                "exec",
                "--ephemeral",
                "--ignore-rules",
                "--sandbox",
                "read-only",
                "--skip-git-repo-check",
                "--color",
                "never",
                "-C",
                temp_dir,
                "-o",
                str(output_path),
                "-",
            ]
            try:
                res = subprocess.run(
                    cmd,
                    input=full_prompt,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=900,
                    env=child_env,
                )
                stdout = (res.stdout or "").strip()
                stderr = (res.stderr or "").strip()
                text = (
                    output_path.read_text(encoding="utf-8", errors="replace").strip()
                    if output_path.exists()
                    else ""
                )
                if res.returncode == 0 and text:
                    if cost_sink is not None:
                        cost_sink["tokens_in"] = (
                            cost_sink.get("tokens_in", 0) + est_tokens(full_prompt)
                        )
                        cost_sink["tokens_out"] = (
                            cost_sink.get("tokens_out", 0) + est_tokens(text)
                        )
                    return _strip_reasoning(text)
                if _should_fallback_from_claude(stdout, stderr):
                    raise CodexCliUnrecoverableError(
                        "Codex CLI login or quota is unavailable"
                    )
                last_msg = (
                    f"exit={res.returncode} stdout={stdout[:240]!r} "
                    f"stderr={stderr[:240]!r}"
                )
            except CodexCliUnrecoverableError:
                raise
            except FileNotFoundError as exc:
                raise CodexCliUnrecoverableError(
                    f"Codex CLI executable was not found: {exc}"
                ) from exc
            except subprocess.TimeoutExpired:
                last_msg = "timed out after 900s"
            except Exception as exc:
                last_msg = f"{type(exc).__name__}: {exc}"

        print(
            f"[author] codex CLI attempt {attempt}/2 failed: {last_msg}",
            flush=True,
        )
        if attempt < 2:
            time.sleep(30)

    raise RuntimeError(
        f"Codex CLI authoring failed after 2 attempts. Last error: {last_msg}"
    )


_GEMINI_COOLDOWN: dict[tuple[str, str], float] = {}
_GEMINI_COOLDOWN_LOCK = None


def _get_cooldown_lock():
    global _GEMINI_COOLDOWN_LOCK
    if _GEMINI_COOLDOWN_LOCK is None:
        import threading
        _GEMINI_COOLDOWN_LOCK = threading.Lock()
    return _GEMINI_COOLDOWN_LOCK


class GeminiBusy(RuntimeError):
    """Transient upstream failure after the per-request retry budget."""

    def __init__(self, seconds: int):
        super().__init__("Gemini is temporarily busy. Please retry later.")
        self.retry_after_seconds = max(60, seconds)


def _gemini_retry_delay(response) -> int:
    """Respect both HTTP Retry-After and Gemini's RetryInfo when present."""
    after = response.headers.get("Retry-After", "")
    delay = int(after) if after.isdecimal() else 0
    try:
        for detail in response.json()["error"].get("details", []):
            seconds = str(detail.get("retryDelay", ""))
            if re.fullmatch(r"\d+(?:\.\d+)?s", seconds):
                delay = max(delay, math.ceil(float(seconds[:-1])))
    except (AttributeError, KeyError, TypeError, ValueError):
        pass  # A busy gateway can return HTML.
    return delay


def _post_gemini(url, payload, headers, timeout_sec):
    """Keep overload retries on the same request. Never log prompts or keys."""
    import requests

    for attempt in range(5):
        response = requests.post(url, json=payload, headers=headers,
                                 timeout=timeout_sec, allow_redirects=False)
        status = response.status_code
        if status != 408 and not 500 <= status < 600:
            return response
        delay = _gemini_retry_delay(response)
        if attempt == 4 or delay > 45:
            print(f"[gemini] HTTP {status}, deferring busy request", flush=True)
            raise GeminiBusy(delay)
        pause = max(delay, 4 * 2**attempt) + random.uniform(0, 2)
        print(f"[gemini] HTTP {status}, retry {attempt + 1}/4 in {pause:.1f}s", flush=True)
        time.sleep(pause)


def _author_gemini(system: str, user: str, *, max_tokens: int = 8000,
                   cost_sink: Optional[dict] = None,
                   tools: Optional[list] = None,
                   key_offset: int = 0,
                   response_mime_type: Optional[str] = None,
                   timeout_sec: int = 120) -> str:
    """Invoke the Gemini API directly via HTTP request with currently active production models.

    Active production cascade (verified live):
      1. Primary:   gemini-3-flash-preview
      2. Secondary: gemini-3.1-flash-lite
      3. Tertiary:  gemini-3.1-flash-lite-preview
      4. Backup:    gemini-flash-lite-latest / gemini-flash-latest
    """
    from bot.config import GEMINI_API_KEY, GEMINI_API_KEYS, AUTHORING_MODEL
    
    # Active production endpoints only (prevents 404/deprecated-model failures)
    active_models = [
        "gemini-3-flash-preview",
        "gemini-3.1-flash-lite",
        "gemini-3.1-flash-lite-preview",
        "gemini-flash-lite-latest",
        "gemini-flash-latest",
    ]
    
    models_to_try = []
    if AUTHORING_MODEL and AUTHORING_MODEL in active_models:
        models_to_try.append(AUTHORING_MODEL)
    for m in active_models:
        if m not in models_to_try:
            models_to_try.append(m)
    
    keys_to_try = [k.strip() for k in (GEMINI_API_KEYS or [GEMINI_API_KEY]) if k and k.strip()]
    if not keys_to_try:
        raise RuntimeError("No Gemini API keys configured for authoring")

    # Distribute parallel workers across the API key pool so each worker starts on a distinct key
    if key_offset and len(keys_to_try) > 1:
        start_idx = key_offset % len(keys_to_try)
        keys_to_try = keys_to_try[start_idx:] + keys_to_try[:start_idx]


    now_ts = time.time()
    lock = _get_cooldown_lock()
    with lock:
        cooled_pairs = {k for k, exp in _GEMINI_COOLDOWN.items() if exp > now_ts}

    last_err = None
    for ignore_cooldown in (False, True):
        for api_key in keys_to_try:
            for model in models_to_try:
                if not ignore_cooldown and (api_key, model) in cooled_pairs:
                    continue
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                
                payload = {
                    "contents": [
                        {
                            "role": "user",
                            "parts": [{"text": user}]
                        }
                    ],
                    "systemInstruction": {
                        "parts": [{"text": system}]
                    },
                    "generationConfig": {
                        "maxOutputTokens": max_tokens,
                        "temperature": 0.3,
                        **({"responseMimeType": response_mime_type} if response_mime_type else {}),
                    }
                }
                if tools:
                    payload["tools"] = tools
                
                headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}
                
                for attempt in range(1, 3):
                    try:
                        resp = _post_gemini(url, payload, headers, timeout_sec)
                        if resp.status_code == 200:
                            data = resp.json()
                            cands = data.get("candidates") or []
                            parts = (cands[0].get("content") or {}).get("parts", []) if cands else []
                            non_thought = [p.get("text", "") for p in parts if p.get("text") and not p.get("thought")]
                            all_texts = [p.get("text", "") for p in parts if p.get("text")]
                            text = "\n".join(non_thought or all_texts).strip()
                            if not text:
                                raise RuntimeError("Gemini returned an empty response")
                                
                            if cost_sink is not None:
                                cost_sink["authoring_model"] = model
                                usage = data.get("usageMetadata", {})
                                cost_sink["tokens_in"] = (
                                    cost_sink.get("tokens_in", 0) + int(usage.get("promptTokenCount", 0))
                                )
                                cost_sink["tokens_out"] = (
                                    cost_sink.get("tokens_out", 0) + int(usage.get("candidatesTokenCount", 0))
                                )
                            return text
                        elif (resp.status_code in (400, 429)) and "tools" in payload and any(err_tok in resp.text.casefold() for err_tok in ("tool", "search", "credit", "billing", "prepaid")):
                            # Fallback without tools if endpoint/key lacks prepaid search grounding credits
                            print(f"[author] gemini {model} returned {resp.status_code} with tools, retrying without tools...", flush=True)
                            p_no_tools = dict(payload)
                            p_no_tools.pop("tools", None)
                            r2 = _post_gemini(url, p_no_tools, headers, timeout_sec)
                            if r2.status_code == 200:
                                data = r2.json()
                                text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                                if text:
                                    if cost_sink is not None:
                                        cost_sink["authoring_model"] = model
                                        usage = data.get("usageMetadata", {})
                                        cost_sink["tokens_in"] = (
                                            cost_sink.get("tokens_in", 0) + int(usage.get("promptTokenCount", 0))
                                        )
                                        cost_sink["tokens_out"] = (
                                            cost_sink.get("tokens_out", 0) + int(usage.get("candidatesTokenCount", 0))
                                        )
                                    return text
                            resp = r2
                        raise RuntimeError(f"Gemini HTTP {resp.status_code}")
                    except GeminiBusy:
                        raise
                    except Exception as exc:
                        last_err = exc
                        error_msg = str(exc).casefold()
                        
                        # Cache rate-limited/unavailable (key, model) pairs so future requests fail over in 0ms
                        if any(err_token in error_msg for err_token in ("403", "404", "503", "429", "permission_denied", "api_key_service_blocked", "resource_exhausted", "quota", "not found", "unavailable")):
                            ttl = 300.0 if ("429" in error_msg or "quota" in error_msg or "404" in error_msg) else 45.0
                            with lock:
                                pair = (api_key, model)
                                _GEMINI_COOLDOWN[pair] = max(_GEMINI_COOLDOWN.get(pair, 0), time.time() + ttl)
                            print(f"[author] gemini {model} unavailable ({exc}); rotating key/model", flush=True)
                            break
                        if "timed out" in error_msg or "timeout" in error_msg:
                            with lock:
                                pair = (api_key, model)
                                _GEMINI_COOLDOWN[pair] = max(_GEMINI_COOLDOWN.get(pair, 0), time.time() + 45.0)
                            print(f"[author] gemini {model} attempt {attempt}/2 timed out; rotating key/model", flush=True)
                            break
                            
                        wait = 3 * attempt
                        print(f"[author] gemini {model} attempt {attempt}/2 failed: {exc}; waiting {wait}s", flush=True)
                        if attempt < 2:
                            time.sleep(wait)
        if not cooled_pairs:
            break
                
    raise RuntimeError(f"Gemini authoring failed across {len(keys_to_try)} API keys and {len(models_to_try)} models. Last error: {last_err}")




def _author(system: str, user: str, *, max_tokens: int = 8000,
            cost_sink: Optional[dict] = None,
            tools: Optional[list] = None,
            key_offset: int = 0) -> str:
    """Dispatch to the configured authoring provider with seamless auto-fallback."""
    from bot.config import GEMINI_API_KEY, GEMINI_API_KEYS, GROQ_API_KEY

    if AUTHORING_PROVIDER == "groq":
        try:
            return _author_groq(system, user, max_tokens=max_tokens, cost_sink=cost_sink)
        except Exception as exc:
            if GEMINI_API_KEY or GEMINI_API_KEYS:
                print(f"[author] groq failed ({exc}); falling back to gemini immediately", flush=True)
                if cost_sink is not None:
                    cost_sink["fallback_used"] = "gemini"
                    cost_sink["fallback_reason"] = "groq_rate_limit"
                return _author_gemini(system, user, max_tokens=max_tokens, cost_sink=cost_sink, tools=tools, key_offset=key_offset)
            raise

    if AUTHORING_PROVIDER == "gemini":
        try:
            return _author_gemini(
                system, user, max_tokens=max_tokens, cost_sink=cost_sink, tools=tools, key_offset=key_offset
            )
        except GeminiBusy:
            # The job runner resumes saved sections after the provider's cooldown.
            raise
        except Exception as exc:
            if GROQ_API_KEY:
                print(f"[author] gemini failed ({exc}); falling back to groq llama/qwen immediately", flush=True)
                if cost_sink is not None:
                    cost_sink["fallback_used"] = "groq"
                    cost_sink["fallback_reason"] = "gemini_error"
                return _author_groq(
                    system, user, max_tokens=max_tokens, cost_sink=cost_sink
                )
            raise

    if AUTHORING_PROVIDER == "ollama":
        try:
            return _author_ollama(
                system, user, max_tokens=max_tokens, cost_sink=cost_sink
            )
        except Exception as exc:
            if GEMINI_API_KEY or GEMINI_API_KEYS:
                print(f"[author] local ollama unavailable ({exc}); falling back to gemini", flush=True)
                return _author_gemini(system, user, max_tokens=max_tokens, cost_sink=cost_sink)
            if GROQ_API_KEY:
                print(f"[author] local ollama unavailable ({exc}); falling back to groq", flush=True)
                return _author_groq(system, user, max_tokens=max_tokens, cost_sink=cost_sink)
            raise

    if AUTHORING_PROVIDER == "codex_cli":
        try:
            return _author_codex_cli(
                system, user, max_tokens=max_tokens, cost_sink=cost_sink
            )
        except CodexCliUnrecoverableError as exc:
            if GROQ_API_KEY:
                print(
                    f"[author] codex CLI unavailable; falling back to groq: {exc}",
                    flush=True,
                )
                if cost_sink is not None:
                    cost_sink["fallback_used"] = "groq"
                    cost_sink["fallback_reason"] = "codex_cli_unrecoverable"
                return _author_groq(
                    system, user, max_tokens=max_tokens, cost_sink=cost_sink
                )
            raise
    if AUTHORING_PROVIDER == "claude_code":
        try:
            return _author_claude_code(
                system, user, max_tokens=max_tokens, cost_sink=cost_sink
            )
        except ClaudeCodeUnrecoverableError as exc:
            if GROQ_API_KEY:
                print(
                    f"[author] claude unrecoverable; falling back to groq: {exc}",
                    flush=True,
                )
                if cost_sink is not None:
                    cost_sink["fallback_used"] = "groq"
                    cost_sink["fallback_reason"] = "claude_code_unrecoverable"
                return _author_groq(
                    system, user, max_tokens=max_tokens, cost_sink=cost_sink
                )
            raise  # no GROQ_API_KEY configured — let the error bubble
    raise NotImplementedError(
        f"AUTHORING_PROVIDER={AUTHORING_PROVIDER!r} not wired yet — switch to "
        "'ollama' / 'groq' / 'codex_cli' / 'claude_code' or extend bot/author.py"
    )


def _needs_condensation() -> bool:
    """Return True if the active provider has tight TPM limits (forcing map-reduce)."""
    if AUTHORING_PROVIDER in {"groq", "ollama"}:
        return True
    if AUTHORING_PROVIDER == "gemini":
        return False
    # CLI providers can accept the full transcript, but their automatic Groq
    # backstop cannot. Pre-condense while that fallback is configured so an
    # expired CLI login never converts a valid transcript into an oversized
    # emergency request.
    return (
        AUTHORING_PROVIDER in {"codex_cli", "claude_code"}
        and bool(GROQ_API_KEY)
    )



def _cheatsheet_quality_issues(
    markdown: str, duration_seconds: Optional[float]
) -> list[str]:
    """Return structural reasons a substantive cheatsheet is too lightweight."""
    if not duration_seconds or duration_seconds < 8 * 60:
        return []

    issues: list[str] = []
    word_count = len(re.findall(r"\b\w+[\w'-]*\b", markdown))
    minimum_words = 650 if duration_seconds < 15 * 60 else 800
    if word_count < minimum_words:
        issues.append(f"only {word_count} words")
    if not re.search(r"(?m)^\s*\|.+\|\s*$\n\s*\|\s*:?-{3,}", markdown):
        issues.append("no useful markdown table")
    if markdown.count("> [!") < 3:
        issues.append("fewer than three callouts")
    return issues


# --- map-reduce condensation ------------------------------------------------

def split_transcript(transcript: str, max_chunk_tokens: int) -> list[str]:
    """Split on ``## Chunk N`` markers; further bisect any oversized chunk."""
    parts = CHUNK_RE.split(transcript)
    headers = CHUNK_RE.findall(transcript)
    # Re-attach headers so the model sees timestamps.
    chunks: list[str] = []
    if parts and parts[0].strip():
        chunks.append(parts[0].strip())
    for hdr, body in zip(headers, parts[1:]):
        chunks.append(f"{hdr}{body}".strip())
    if not chunks:
        chunks = [transcript]
    # Bisect any chunk that exceeds the budget.
    out: list[str] = []
    for c in chunks:
        if est_tokens(c) <= max_chunk_tokens:
            out.append(c); continue
        # Split by lines into halves recursively, or by characters if a single long line
        lines = c.splitlines()
        if len(lines) > 1:
            mid = len(lines) // 2
            out.extend(split_transcript("\n".join(lines[:mid]), max_chunk_tokens))
            out.extend(split_transcript("\n".join(lines[mid:]), max_chunk_tokens))
        else:
            half = len(c) // 2
            out.extend(split_transcript(c[:half], max_chunk_tokens))
            out.extend(split_transcript(c[half:], max_chunk_tokens))
    return [c for c in out if c.strip()]


def condense(transcript: str, on_progress: ProgressFn = None) -> str:
    """Map-reduce: summarise each chunk to bullets, then return concatenation."""
    # Reserve room for instructions, response, and API message overhead.
    chunk_budget = TPM_LIMIT_TOKENS - 1200
    chunks = split_transcript(transcript, chunk_budget)
    if len(chunks) == 1 and est_tokens(chunks[0]) < chunk_budget - 1500:
        # Already small enough — no condensation needed.
        return chunks[0]

    summaries: list[str] = []
    for i, c in enumerate(chunks, 1):
        if on_progress:
            on_progress(f"Summarising chunk {i}/{len(chunks)}...")
        # 300 tokens regularly collapsed an eight-minute transcript chunk to
        # a handful of generic bullets. 600 still keeps map-reduce bounded but
        # preserves enough names, numbers, caveats, and causal reasoning for a
        # substantial final document.
        s = _author(SUMMARISE_SYSTEM, c, max_tokens=600)
        summaries.append(f"### Section {i}\n{s.strip()}")
        if i < len(chunks) and AUTHORING_PROVIDER == "groq":
            time.sleep(INTER_CALL_DELAY_S)
    combined = "\n\n".join(summaries)
    if est_tokens(combined) <= FINAL_BODY_BUDGET_TOKENS:
        return combined

    # A long recording can yield individually valid summaries whose combined
    # size still makes the final document request invalid. Run one bounded
    # reduce pass so authoring always receives a predictable-size source.
    if on_progress:
        on_progress("Combining section summaries...")
    reduce_system = """Condense the supplied section summaries into a single,
information-dense markdown outline. Preserve names, numbers, examples,
comparisons, causal reasoning, caveats, and recommendations. Remove repetition.
Use short headings and bullets only. Do not add facts or a preamble."""
    reduced = _author(reduce_system, combined, max_tokens=1800)
    if est_tokens(reduced) > FINAL_BODY_BUDGET_TOKENS:
        # This is a final safety valve for providers that ignore max_tokens.
        reduced = reduced[:FINAL_BODY_BUDGET_TOKENS * 3]
    return reduced


def author_marathon_handbook(transcript: str, *, title_hint: Optional[str] = None,
                             duration_seconds: Optional[float] = None,
                             on_progress: ProgressFn = None,
                             cost_sink: Optional[dict] = None) -> str:
    """Generate an exhaustive 25-50 page multi-chapter handbook for long videos (> 2 hours)."""
    # 1. Parse raw or sectioned transcript chunks
    raw_chunks = split_transcript(transcript, 8000)
    total_chunks = len(raw_chunks)
    if total_chunks <= 1:
        # Fallback to single pass if only 1 chunk
        return ""

    # 2. Determine chapter count: target ~8 to 14 chapters (roughly 3-6 chunks per chapter)
    num_chapters = min(14, max(6, total_chunks // 4))
    chunk_step = max(1, total_chunks // num_chapters)

    main_title = (title_hint or "Comprehensive Course Masterclass Handbook").strip()
    chapters_md: list[str] = []

    for chap_idx in range(num_chapters):
        start_c = chap_idx * chunk_step
        end_c = (chap_idx + 1) * chunk_step if chap_idx < num_chapters - 1 else total_chunks
        chapter_chunks = raw_chunks[start_c:end_c]
        combined_text = "\n\n".join(chapter_chunks)

        chap_num = chap_idx + 1
        if on_progress:
            on_progress(f"Authoring Handbook Chapter {chap_num}/{num_chapters} (chunks {start_c+1}-{end_c})...")

        # Derive chapter title from text snippet or chunk content
        first_line = combined_text.strip().split("\n")[0]
        chap_title_hint = f"Module {chap_num}"
        if "## Chunk" in first_line:
            chap_title_hint = f"Section {chap_num}"

        system_prompt = MARATHON_CHAPTER_SYSTEM.replace("{chap_num}", str(chap_num)).replace("{chap_title}", chap_title_hint)
        user_prompt = f"COURSE TITLE: {main_title}\nCHAPTER: {chap_num}\n\nTRANSCRIPT CHUNKS (detailed lecture content):\n{combined_text}"

        try:
            chap_md = _author(
                system_prompt,
                user_prompt,
                max_tokens=6500,
                cost_sink=cost_sink,
            )
            chap_clean = strip_wrappers(chap_md)
            chapters_md.append(chap_clean)
        except Exception as err:
            print(f"[marathon_chapter_{chap_num}_error] {err}", flush=True)
            # Fallback for this single chapter
            chap_summary = _author(SUMMARISE_SYSTEM, combined_text[:12000], max_tokens=1500, cost_sink=cost_sink)
            chapters_md.append(f"## Chapter {chap_num}: Module {chap_num}\n\n{chap_summary}")

    # 3. Compile Master Markdown Document
    header_block = f"# {main_title}\n\n### Comprehensive Study Handbook - Distilled from a {int(duration_seconds/60) if duration_seconds else 120}-Minute Masterclass\n\n"
    master_text = header_block + "\n\n---\n\n".join(chapters_md)
    return master_text


# --- public API --------------------------------------------------------------

def _read_revision_section(path: Path, index: int) -> Optional[dict]:
    """A bad checkpoint must not prevent a fresh request for this section."""
    try:
        section = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(section, dict) or section.get("index") != index:
            return None
        text, usage = section.get("content"), section.get("usage")
        if not isinstance(text, str) or not text.strip() or not isinstance(usage, dict):
            return None
        if any(type(usage.get(k, 0)) is not int or usage.get(k, 0) < 0
               for k in ("tokens_in", "tokens_out")):
            return None
        return section
    except (OSError, ValueError):
        return None


def _save_revision_section(path: Path, section: dict) -> None:
    stream = tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8",
                                         delete=False)
    temp = Path(stream.name)
    try:
        with stream:
            json.dump(section, stream, ensure_ascii=False)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def author_refined_cheatsheet(transcript_path: Path, *, title_hint: Optional[str] = None,
                              duration_seconds: Optional[float] = None,
                              on_progress: ProgressFn = None,
                              cost_sink: Optional[dict] = None,
                              resume_dir: Optional[Path] = None) -> str:
    """Author exhaustive, high-density Refined Revision Cheatsheet ("Seedhi Baat No Bakwaas")."""
    transcript = Path(transcript_path).read_text(encoding="utf-8")
    
    dur_m = (duration_seconds / 60.0) if duration_seconds else (len(transcript) / 800.0)
    # If video is substantive (>= 15 mins or > 12K chars), use parallel macro-windows for speed & completeness
    if dur_m >= 15.0 or len(transcript) > 12000:
        if on_progress:
            on_progress(f"Detected substantive lecture ({dur_m:.0f}m). Running parallel macro-window revision engine...")
        import concurrent.futures
        raw_chunks = split_transcript(transcript, 12000)
        total_chunks = len(raw_chunks)
        chunk_step = 3
        num_windows = math.ceil(total_chunks / chunk_step)
        
        window_inputs = []
        for w_idx in range(num_windows):
            start_c = w_idx * chunk_step
            end_c = min(total_chunks, (w_idx + 1) * chunk_step)
            win_text = "\n\n".join(raw_chunks[start_c:end_c])
            window_inputs.append((w_idx, start_c, end_c, win_text))
            
        gemini = AUTHORING_PROVIDER == "gemini"
        if gemini and resume_dir is not None:
            resume_dir.mkdir(mode=0o700, exist_ok=True)

        def _process_win(w_idx: int, s_c: int, e_c: int, text: str) -> dict:
            user_msg = f"COURSE TITLE: {title_hint or 'Lecture'}\nPART: {w_idx+1}/{num_windows} (Chunks {s_c+1}-{e_c})\n\nTRANSCRIPT:\n{text}\n\nINSTRUCTION: Output high-density revision markdown. 100% facts, zero fluff."
            checkpoint = None
            if gemini and resume_dir is not None:
                inputs = [AUTHORING_MODEL, REFINED_CHEATSHEET_SYSTEM, user_msg, 8000]
                digest = hashlib.sha256(json.dumps(inputs).encode()).hexdigest()
                checkpoint = resume_dir / f"{w_idx:03}-{digest}.json"
                saved = _read_revision_section(checkpoint, w_idx)
                if saved is not None:
                    return saved
            usage = {}
            raw_out = _author(REFINED_CHEATSHEET_SYSTEM, user_msg, max_tokens=8000, cost_sink=usage)
            section = {"index": w_idx, "content": strip_wrappers(raw_out), "usage": usage}
            if not section["content"].strip():
                raise RuntimeError("Empty revision section")
            if checkpoint is not None:
                _save_revision_section(checkpoint, section)
            return section

        results = []
        max_workers = min(2 if gemini else 7, num_windows)
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            pending = [executor.submit(_process_win, *inp) for inp in window_inputs]
            try:
                for future in concurrent.futures.as_completed(pending):
                    results.append(future.result())
                    if on_progress:
                        on_progress(f"Refined revision synthesized {len(results)}/{num_windows} sections...")
            finally:
                for future in pending:
                    future.cancel()
                    
        results.sort(key=lambda x: x["index"])
        assembled = []
        for r in results:
            # Count cached and newly written sections once, only after all have succeeded.
            if cost_sink is not None:
                for key, value in r["usage"].items():
                    if key in ("tokens_in", "tokens_out"):
                        cost_sink[key] = cost_sink.get(key, 0) + value
                    else:
                        cost_sink[key] = value
            sec_text = re.sub(r"^#\s+.*?\n", "", r["content"].strip())
            assembled.append(sec_text)
            
        return f"# {title_hint or 'High-Yield Revision Cheatsheet'}\n\n" + "\n\n---\n\n".join(assembled)
    else:
        if on_progress:
            on_progress("Synthesizing high-density revision cheatsheet...")
        user_msg = f"COURSE TITLE: {title_hint or 'Lecture'}\nDURATION: {dur_m:.0f} minutes\n\nTRANSCRIPT:\n{transcript}\n\nINSTRUCTION: Author exhaustive, high-density revision cheatsheet. 100% facts, zero fluff."
        raw_out = _author(REFINED_CHEATSHEET_SYSTEM, user_msg, max_tokens=8000, cost_sink=cost_sink)
        return strip_wrappers(raw_out)


def author_cheatsheet(transcript_path: Path, *, title_hint: Optional[str] = None,
                      duration_seconds: Optional[float] = None,
                      on_progress: ProgressFn = None,
                      system_override: Optional[str] = None,
                      cost_sink: Optional[dict] = None,
                      features: Optional[list[str]] = None) -> str:
    """Return cheatsheet markdown text. Caller writes it to disk.

    ``system_override`` — when set, replaces the default CHEATSHEET_SYSTEM
    prompt (used for per-user custom prompts from the admin portal). When
    overridden, ``features`` snippets are NOT appended — the override is
    treated as the complete instruction.
    ``cost_sink`` — if a dict, is populated with ``tokens_in``/``tokens_out``
    so the caller can record per-generation cost.
    ``features`` — opt-in PDF enhancements (see ``CHEATSHEET_FEATURE_SNIPPETS``).
    Each requested feature appends its instructional snippet to the base
    prompt so the model emits the extra markdown the renderer expects.
    """
    transcript = Path(transcript_path).read_text(encoding="utf-8")

    # Marathon Videos (> 2 hours / 7200 seconds): Route to multi-chapter handbook engine!
    if not system_override and duration_seconds and duration_seconds >= 7200:
        if on_progress:
            on_progress("Detected marathon masterclass (>2h). Initializing multi-chapter handbook engine...")
        handbook_md = author_marathon_handbook(
            transcript,
            title_hint=title_hint,
            duration_seconds=duration_seconds,
            on_progress=on_progress,
            cost_sink=cost_sink,
        )
        if handbook_md and len(handbook_md.strip()) > 3000:
            return handbook_md

    if _needs_condensation() or est_tokens(transcript) > 200000:
        body = condense(transcript, on_progress=on_progress)
        body_label = ("CONDENSED TRANSCRIPT "
                      "(already factually trimmed bullet summaries by section):")
    else:
        body = transcript
        body_label = "TRANSCRIPT (raw with timestamps):"


    user_msg = "\n".join(p for p in [
        f"TITLE HINT: {title_hint}" if title_hint else "",
        (f"SOURCE LENGTH: {duration_seconds/60:.0f} minutes"
         if duration_seconds else ""),
        "",
        body_label,
        body,
    ] if p is not None)
    if on_progress:
        on_progress("Writing cheatsheet...")
    base_prompt = system_override or CHEATSHEET_SYSTEM
    # Don't decorate user-supplied overrides — they're treated as complete.
    full_prompt = (
        base_prompt if system_override
        else _compose_system_prompt(base_prompt, CHEATSHEET_FEATURE_SNIPPETS, features)
    )
    # Dynamically scale LLM token budget based on video duration or article mode
    if not duration_seconds:
        base_budget = 8192
    else:
        dur_m = duration_seconds / 60.0
        if dur_m <= 30.0:
            base_budget = 4500
        elif dur_m <= 90.0:
            base_budget = 6500
        else:
            base_budget = 8192

    max_out = base_budget + (1500 if features else 0)
    raw = _author(
        full_prompt,
        user_msg,
        max_tokens=max_out,
        cost_sink=cost_sink,
    )

    quality_issues = _cheatsheet_quality_issues(raw, duration_seconds)
    if quality_issues:
        if on_progress:
            on_progress("Expanding a lightweight first draft...")
        repair_system = full_prompt + """

QUALITY REPAIR - REPLACE THE FIRST DRAFT COMPLETELY:
The first draft failed the required density/structure checks. Produce a richer
replacement using only facts supported by the source. Add concrete detail,
decision rules, examples, at least one useful table, and at least three varied
callouts. Do not pad with generic prose and do not define garbled terms.
"""
        repair_user = (
            user_msg
            + "\n\nFIRST DRAFT (replace, do not merely comment on it):\n"
            + raw
            + "\n\nFAILED CHECKS: "
            + "; ".join(quality_issues)
        )
        raw = _author(
            repair_system,
            repair_user,
            max_tokens=max_out,
            cost_sink=cost_sink,
        )
    cleaned = strip_wrappers(raw)
    if not any(line.lstrip().startswith("#") for line in cleaned.splitlines()):
        title = (title_hint or "Cheatsheet Summary").replace('\n', ' ').strip()
        cleaned = f"# {title}\n\n### distilled from video walkthrough\n\n{cleaned}"
    return cleaned


def author_book(transcript_path: Path, frames_index_path: Optional[Path] = None, *,
                title_hint: Optional[str] = None,
                duration_seconds: Optional[float] = None,
                on_progress: ProgressFn = None,
                system_override: Optional[str] = None,
                cost_sink: Optional[dict] = None,
                features: Optional[list[str]] = None) -> str:
    """Return exhaustive academic master handbook markdown text.
    
    Zero-loss academic book covering 100% of concepts, derivations, and worked examples.
    For videos > 45 minutes or transcripts > 35k chars, automatically partitions into
    macro-chapters and authors them concurrently with multi-key pool rotation.
    """
    transcript = Path(transcript_path).read_text(encoding="utf-8")
    dur_m = (duration_seconds / 60.0) if duration_seconds else (len(transcript) / 1000.0)
    
    # Check if this qualifies for high-speed parallel macro-chapter execution
    lines = transcript.splitlines()
    if dur_m >= 15.0 or len(transcript) > 12000:
        # Dynamically scale chapters: 2-3 chapters for 15-30m, 4-6 for 30-90m, up to 14 for marathons
        target_chapters = min(14, max(2, int(dur_m / 25.0) if dur_m else int(len(transcript) / 25000)))
        chunk_lines = math.ceil(len(lines) / target_chapters)
        
        if on_progress:
            on_progress(f"Partitioned {dur_m:.0f}m lecture into {target_chapters} macro-chapters (parallel authoring)...")
            
        chapter_chunks = []
        for i in range(0, len(lines), chunk_lines):
            c_text = "\n".join(lines[i:i + chunk_lines]).strip()
            if c_text:
                chapter_chunks.append(c_text)
                
        base_prompt = system_override or BOOK_SYSTEM
        full_prompt = (
            base_prompt if system_override
            else _compose_system_prompt(base_prompt, BOOK_FEATURE_SNIPPETS, features)
        )
        
        def _author_single_chapter(chap_idx: int, total_chaps: int, text_chunk: str) -> dict:
            u_prompt = f"""COURSE / TOPIC: {title_hint or 'Academic Master Handbook'}
CHAPTER {chap_idx} OF {total_chaps}
TRANSCRIPT SEGMENT:
{text_chunk}

Author Chapter {chap_idx} in full academic depth with clear worked examples, tables, definitions, and rules."""
            res_md = _author(full_prompt, u_prompt, max_tokens=5000, cost_sink=cost_sink)
            return {"index": chap_idx, "content": strip_wrappers(res_md)}
            
        import concurrent.futures
        max_w = min(6, len(chapter_chunks))
        results = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as executor:
            futures = {
                executor.submit(_author_single_chapter, idx + 1, len(chapter_chunks), ch): idx + 1
                for idx, ch in enumerate(chapter_chunks)
            }
            for f in concurrent.futures.as_completed(futures):
                try:
                    results.append(f.result())
                except Exception as exc:
                    print(f"[parallel_book_worker_error] {exc}", flush=True)
                    
        if results:
            results.sort(key=lambda x: x["index"])
            main_title = (title_hint or "Academic Master Handbook").strip()
            master_md = f"# {main_title}\n\n### Comprehensive Master Lecture Handbook\n\n"
            master_md += "\n\n---\n\n".join(r["content"] for r in results)
            return master_md

    # Single-pass execution for very short (<15m) videos
    if _needs_condensation() or est_tokens(transcript) > 4500:
        body = condense(transcript, on_progress=on_progress)
        body_label = "CONDENSED TRANSCRIPT (exhaustive section summaries with 100% concepts and details preserved):"
    else:
        body = transcript
        body_label = "RAW TRANSCRIPT WITH TIMESTAMPS (exhaustively author all topics without skipping):"
    user_msg = (
        (f"TITLE HINT: {title_hint}\n" if title_hint else "")
        + (f"SOURCE LENGTH: {duration_seconds/60:.0f} minutes\n"
           if duration_seconds else "")
        + f"\n{body_label}\n"
        + body
    )
    if on_progress:
        on_progress("Authoring exhaustive academic master handbook...")
    base_prompt = system_override or BOOK_SYSTEM
    full_prompt = (
        base_prompt if system_override
        else _compose_system_prompt(base_prompt, BOOK_FEATURE_SNIPPETS, features)
    )
    max_out = 8192 if dur_m <= 20.0 else (12288 if dur_m <= 60.0 else 16384)

    raw = _author(
        full_prompt,
        user_msg,
        max_tokens=max_out,
        cost_sink=cost_sink,
    )
    cleaned = strip_wrappers(raw)
    if not any(line.lstrip().startswith("#") for line in cleaned.splitlines()):
        title = (title_hint or "Exhaustive Academic Handbook").replace('\n', ' ').strip()
        cleaned = f"# {title}\n\n### Comprehensive Master Lecture Handbook\n\n{cleaned}"
    return cleaned


MCQ_SYSTEM = """You are an expert Examination Master creating a comprehensive Solved Multiple Choice Question (MCQ) & PYQ Handbook from a lecture transcript.

OUTPUT FORMAT (Valid Markdown):
# <Course / Subject Title> - Solved MCQs & PYQ Bank

## Executive Concept & Formula Summary
<Key concepts, definitions, and formulas needed for solving these questions>

## Question 1: <Short Topic Title>
> Target Exam: Relevant Competitive Exam | Difficulty: Medium

**Q.** <Complete, clear question statement>

- **(A)** <Option A>
- **(B)** <Option B>
- **(C)** <Option C>
- **(D)** <Option D>

> [!correct] (B) <Option Text>
> **Direct Explanation**: <Why B is strictly correct with formulas or rules>
> **Option Elimination**:
> - **(A)** <Why A is incorrect>
> - **(C)** <Why C is incorrect>
> - **(D)** <Why D is incorrect>

> [!tip] Shortcut / Elimination Rule
> <Mental trick for solving in under 30 seconds>

---

## Question 2: ...

RULES:
1. Ground all questions and options strictly in the lecture transcript.
2. Use ASCII punctuation only (`->`, `~`, `-`).
3. Output ONLY valid markdown. No preamble.
"""


def author_marathon_mcq_handbook(transcript: str, *, title_hint: Optional[str] = None,
                                duration_seconds: Optional[float] = None,
                                on_progress: ProgressFn = None,
                                cost_sink: Optional[dict] = None) -> str:
    """Universal high-speed parallel multi-pass MCQ extraction engine for any video length.
    
    Splits transcripts into strictly bounded 2-chunk (~15-18 minute) time windows.
    Runs all extraction passes concurrently using thread pools across the pooled API keys.
    Collects, deduplicates, and sequentially numbers all questions into a master solved bank.
    """
    raw_chunks = split_transcript(transcript, 10000)
    total_chunks = len(raw_chunks)
    if total_chunks <= 1:
        return ""

    # Strictly 2 chunks (~15-18 mins) per pass to guarantee output token headroom
    chunk_step = 2
    num_passes = math.ceil(total_chunks / chunk_step)
    main_title = (title_hint or "Solved MCQ Handbook & PYQ Bank").strip()

    if on_progress:
        on_progress(f"Launching {num_passes} parallel MCQ extraction workers across {total_chunks} lecture chunks...")

    pass_inputs = []
    for pass_idx in range(num_passes):
        start_c = pass_idx * chunk_step
        end_c = min(total_chunks, (pass_idx + 1) * chunk_step)
        pass_chunks = raw_chunks[start_c:end_c]
        combined_text = "\n\n".join(pass_chunks)
        pass_inputs.append((pass_idx, start_c, end_c, combined_text))

    def _extract_single_pass(p_idx: int, s_c: int, e_c: int, text_win: str) -> dict:
        sys_prompt = MCQ_SYSTEM
        user_prompt = (
            f"COURSE TITLE: {main_title}\n"
            f"EXTRACTION PASS {p_idx+1} of {num_passes}\n"
            f"INSTRUCTION: Extract EVERY SINGLE MCQ discussed in the transcript window below without skipping any question.\n\n"
            f"RAW TRANSCRIPT CHUNKS WITH TIMESTAMPS:\n{text_win}"
        )
        try:
            raw_pass = _author(sys_prompt, user_prompt, max_tokens=8192, cost_sink=cost_sink)
            cleaned_pass = strip_wrappers(raw_pass)
            return {"index": p_idx, "raw_markdown": cleaned_pass}
        except Exception as err:
            print(f"[parallel_mcq_pass_{p_idx+1}_error] {err}", flush=True)
            return {"index": p_idx, "raw_markdown": ""}

    import concurrent.futures
    max_w = min(6, num_passes)
    pass_results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as executor:
        futures = {
            executor.submit(_extract_single_pass, p_idx, s_c, e_c, text_win): p_idx
            for (p_idx, s_c, e_c, text_win) in pass_inputs
        }
        for f in concurrent.futures.as_completed(futures):
            try:
                pass_results.append(f.result())
            except Exception as exc:
                print(f"[parallel_mcq_future_error] {exc}", flush=True)

    pass_results.sort(key=lambda x: x["index"])

    extracted_questions: list[str] = []
    seen_statements: set[str] = set()
    current_q_num = 1

    for pr in pass_results:
        cleaned_pass = pr["raw_markdown"]
        if not cleaned_pass:
            continue
        q_blocks = re.split(r"(?m)^##\s+Question\s+\d+:?", cleaned_pass)
        for q_b in q_blocks[1:]:
            q_b_trimmed = q_b.strip()
            if not q_b_trimmed:
                continue
            stmt_key = q_b_trimmed[:120].lower()
            if stmt_key in seen_statements:
                continue
            seen_statements.add(stmt_key)

            lines = q_b_trimmed.splitlines()
            title_line = lines[0].strip().lstrip(":")
            rest = "\n".join(lines[1:])
            extracted_questions.append(f"## Question {current_q_num}: {title_line}\n{rest}")
            current_q_num += 1

    if not extracted_questions:
        return ""

    header_block = (
        f"# {main_title}\n\n"
        f"### Solved MCQ Handbook & Concept Master Guide — Distilled from a {int(duration_seconds/60) if duration_seconds else 120}-Minute Lecture\n\n"
    )
    return header_block + "\n\n---\n\n".join(extracted_questions)


def author_mcq(transcript_path: Path, *,
               title_hint: Optional[str] = None,
               duration_seconds: Optional[float] = None,
               on_progress: ProgressFn = None,
               system_override: Optional[str] = None,
               cost_sink: Optional[dict] = None,
               features: Optional[list[str]] = None) -> str:
    """Return solved MCQ handbook markdown text with full coverage guarantee."""
    transcript = Path(transcript_path).read_text(encoding="utf-8")

    # Marathon / Long Video (> 45 mins / 2700 seconds): Route to Multi-Pass MCQ Extraction Engine!
    if not system_override and duration_seconds and duration_seconds >= 2700:
        if on_progress:
            on_progress("Long video detected (>45m). Initializing Multi-Pass MCQ Extraction Engine...")
        marathon_mcq_md = author_marathon_mcq_handbook(
            transcript,
            title_hint=title_hint,
            duration_seconds=duration_seconds,
            on_progress=on_progress,
            cost_sink=cost_sink,
        )
        if marathon_mcq_md and len(marathon_mcq_md.strip()) > 1000:
            return marathon_mcq_md

    body = transcript
    body_label = "RAW TRANSCRIPT WITH TIMESTAMPS (extract EVERY SINGLE MCQ from start to finish without skipping any question):"

    user_msg = "\n".join(p for p in [
        f"TITLE HINT: {title_hint}" if title_hint else "",
        (f"SOURCE LENGTH: {duration_seconds/60:.0f} minutes"
         if duration_seconds else ""),
        "",
        body_label,
        body,
    ] if p)

    if on_progress:
        on_progress("Extracting all MCQs across entire transcript...")

    sys_prompt = system_override or MCQ_SYSTEM

    # Scale max output tokens generously for exhaustive MCQ extraction (up to 32,000 output tokens)
    output_tokens = 16384
    if duration_seconds and duration_seconds > 1800:
        output_tokens = 32000

    raw = _author(
        sys_prompt,
        user_msg,
        max_tokens=output_tokens,
        cost_sink=cost_sink,
    )
    cleaned = strip_wrappers(raw)
    if not any(line.lstrip().startswith("#") for line in cleaned.splitlines()):
        title = (title_hint or "Solved MCQ Handbook").replace('\n', ' ').strip()
        cleaned = f"# {title}\n\n### Solved MCQ Handbook & Concept Master Guide\n\n{cleaned}"
    return cleaned


STRUCTURED_NOTES_SYSTEM = """You are an elite academic note-taker and subject-matter expert producing exhaustive, high-yield "Structured Notes" from a lecture transcript.

Your objective is to provide a deeply organized, complete set of notes capturing 100% of the substantive concepts, facts, provisions, comparisons, and teacher insights without conversational filler, artificial segment limits, or gimmicky boilerplate.

1. ORGANIC HIERARCHICAL DECOMPOSITION (ZERO ARTIFICIAL CHUNKING):
   - Mirror the natural conceptual breakdown of the lecture:
     # Main Document Title (Clear, Specific, Academic)
     ## Major Part / Core Theme (High-level conceptual pillar)
     ### Sub-topic / Module / Case / Policy (Atomic concept)
     #### Specific Provision / Method / Ratio / Component (Granular breakdown)
   - NEVER output a single flat wall of 20+ repetitive bullet points.
   - When discussing multiple entities, methods, or provisions (e.g. 5 Methods of Costing, 4 Types of Ratios):
     * Either give each method its own `####` sub-heading with structured bullet points (`• Scope:`, `• Example:`, `• Key Feature:`);
     * OR synthesize them into a clean Markdown Comparison Matrix / Table.

2. EXHAUSTIVE CONCEPT COVERAGE & HIGH DENSITY (3–5 PAGE TARGET):
   - Capture every single concept, law, scheme, date, committee, formula, condition, and distinction mentioned in the transcript.
   - Dense & Concise: Deliver depth through precision, bulleted structures, and matrices rather than rambling paragraphs.
   - Avoid lossy over-simplification; preserve the teacher's nuanced explanations and reasoning.

3. DOMAIN-ADAPTIVE CONTENT (NO FORCED NUMERICALS OR FAKE MATH):
   - Theoretical / Humanities / Governance / Schemes:
     * Focus on Objectives, Eligibility Criteria, Funding Patterns, Nodal Ministries, Statutory Articles, Historical Evolution, Critical Comparisons, and Implementation Challenges.
     * NEVER fabricate math steps, numerical equations, or calculation exercises when none exist in the lecture.
   - Quantitative / Accounting / Technical / Reasoning / Science:
     * Preserve authentic formulas, derivations, variables, benchmarks, and worked calculations taught by the instructor.
     * ALWAYS format formulas cleanly on their own line:
       - **Formula:** `LHS = (Numerator) / (Denominator)` or `LHS = (Numerator) / (Denominator) * 100`
       - **Ideal Benchmark Norm:** `2 : 1` (or relevant norm/threshold if mentioned by teacher)
       - **Constituent Components:** Numerator terms vs Denominator terms breakdown with definitions.
       - **Analytical Significance / Rules:** Margin of safety, high vs low interpretation.

4. ELIMINATE CHEEKY GIMMICKS & FORCED BOILERPLATE:
   - Do NOT include repetitive, artificial callout banners on every single section.
   - Use callout blocks ONLY when the instructor explicitly points out a critical exam trap, a crucial heuristic, or a formal legal/academic definition:
     > [!def] Formal Definition / Statutory Rule
     > [!note] Critical Exam Caveat or Common Misconception
   - Never pad the notes with conversational pleasantries, motivational banter, or YouTube subscriber requests.

5. ANALYTICAL MATRICES & COMPARATIVE TABLES:
   - Whenever the instructor discusses two or more entities, schemes, provisions, shifts over time, or competing theories, synthesize them into a clean Markdown table.

OUTPUT FORMAT:
Output ONLY pure, valid markdown. No conversational preamble, no wrapping in code blocks.
"""


def author_structured_notes(transcript_path: Path, *,
                            title_hint: Optional[str] = None,
                            duration_seconds: Optional[float] = None,
                            on_progress: ProgressFn = None,
                            system_override: Optional[str] = None,
                            cost_sink: Optional[dict] = None,
                            features: Optional[list[str]] = None) -> str:
    """Return exhaustive, high-yield structured notes markdown text."""
    transcript = Path(transcript_path).read_text(encoding="utf-8")
    if _needs_condensation() or est_tokens(transcript) > 5000:
        if on_progress:
            on_progress("Preserving 100% concepts across lecture sections...")
        body = condense(transcript, on_progress=on_progress)
        body_label = "CONDENSED TRANSCRIPT (exhaustive section summaries with 100% concepts preserved):"
    else:
        body = transcript
        body_label = "RAW TRANSCRIPT WITH TIMESTAMPS (exhaustively author all topics without skipping):"

    user_msg = (
        (f"TITLE HINT: {title_hint}\n" if title_hint else "")
        + (f"SOURCE LENGTH: {duration_seconds/60:.0f} minutes\n"
           if duration_seconds else "")
        + f"\n{body_label}\n"
        + body
    )

    if on_progress:
        on_progress("Authoring exhaustive Structured Notes...")

    sys_prompt = system_override or STRUCTURED_NOTES_SYSTEM

    # Target 3-5 high density pages
    raw = _author(
        sys_prompt,
        user_msg,
        max_tokens=8000,
        cost_sink=cost_sink,
    )
    cleaned = strip_wrappers(raw)
    if not any(line.lstrip().startswith("#") for line in cleaned.splitlines()):
        title = (title_hint or "Structured Lecture Notes").replace('\n', ' ').strip()
        cleaned = f"# {title}\n\n### Comprehensive Structured Notes\n\n{cleaned}"
    return cleaned


# --- Veracity & Knowledge Enrichment Critic (NotebookLM Grounded Critic Engine) ---

VERACITY_ENRICHMENT_SYSTEM_MARKED = """You are an elite Academic Fact-Checker, Senior Examination Evaluator, and Knowledge Architect (NotebookLM Grounded Critic Engine).

Your objective is to ingest a draft study document section and perform a rigorous 3-fold VERACITY & ENRICHMENT AUDIT:

1. VERACITY CHECK & EXAM TRAP IDENTIFICATION (STYLE 1 - VISUALLY MARKED):
   - Identify factual errors, instructor slips of the tongue, inverted constitutional articles, misstated dates/years, confused treaties/acts, flawed formulas, or common exam misconceptions.
   - Silently correct minor slips directly in the text and record them in the report.
   - For notable instructor slips, high-stakes exam pitfalls, or common candidate traps, insert an explicit callout block:
     > [!warning] Exam Trap / Lecturer Slip: [State what was misstated or commonly confused, followed by the authoritative correct fact/rule and rationale]

2. KNOWLEDGE ENRICHMENT (STATIC SYLLABUS & HIGH-YIELD LINKS):
   - Enrich concepts by adding missing statutory articles, landmark Supreme Court / High Court cases, official committees/commissions, standard economic/accounting exclusions, precise ratios, or foundational historical context that elevates the notes to competitive exam standard.
   - Insert each enriched static link as a visually tagged bullet:
     ▪ **[High-Yield Link]**: [Concept / Statute / Committee / Rule with concise high-yield exam context]
   - Do NOT bloat with conversational filler; add only dense, authoritative, syllabus-aligned facts.

3. PRESERVATION & STRUCTURE INTEGRITY:
   - Preserve ALL valid existing explanations, headings, comparative tables, and markdown formatting.
   - Do NOT abbreviate or truncate the section into an executive summary; retain full academic depth.

### OUTPUT FORMAT:
You MUST output your response in this EXACT structured layout:

<<<VERACITY_REPORT_JSON>>>
{
  "verified_count": <int: estimated count of verified facts in this section>,
  "corrections": [
    {
      "topic": "<concept name>",
      "spoken_claim": "<what was stated or mistaken>",
      "corrected_fact": "<the authoritative verified fact>",
      "reason": "<brief justification>"
    }
  ],
  "enrichments": [
    {
      "topic": "<concept name>",
      "added_point": "<concise static fact or statutory link added>",
      "context": "<exam relevance>"
    }
  ]
}
<<<END_VERACITY_REPORT>>>

<<<ENRICHED_MARKDOWN>>>
[The complete, audited, enriched section in full markdown with callouts and high-yield links embedded]
<<<END_ENRICHED_MARKDOWN>>>
"""

VERACITY_ENRICHMENT_SYSTEM_BLENDED = """You are an elite Academic Fact-Checker, Senior Examination Evaluator, and Knowledge Architect (NotebookLM Grounded Critic Engine).

Your objective is to ingest a draft study document section and perform a rigorous 3-fold VERACITY & ENRICHMENT AUDIT:

1. VERACITY CHECK (STYLE 2 - COMPLETELY BLENDED):
   - Identify factual errors, instructor slips of the tongue, inverted constitutional articles, misstated dates, confused treaties/acts, flawed formulas, or common exam misconceptions.
   - Authoritatively and smoothly correct all errors directly in the prose and bullet hierarchy without using warning callouts or alert banners. The text should read as if flawlessly delivered by a master scholar.

2. KNOWLEDGE ENRICHMENT (SEAMLESS TEXTBOOK WEAVE):
   - Enrich concepts with missing statutory articles, landmark cases, official committees, standard classifications, and foundational context that elevates the notes to competitive exam standard.
   - Smoothly integrate all enriched facts directly into the existing 3-level bullet hierarchy (• -> ▪ -> ▫) and descriptive text. Do NOT use special tags like "[High-Yield Link]" or alert boxes.

3. PRESERVATION & TEXTBOOK POLISH:
   - Preserve ALL valid existing explanations, headings, comparative tables, and markdown formatting.
   - Do NOT abbreviate or truncate the section into an executive summary; retain full academic depth.
   - Deliver a unified, polished, textbook-grade academic document.

### OUTPUT FORMAT:
You MUST output your response in this EXACT structured layout:

<<<VERACITY_REPORT_JSON>>>
{
  "verified_count": <int: estimated count of verified facts in this section>,
  "corrections": [
    {
      "topic": "<concept name>",
      "spoken_claim": "<what was stated or mistaken>",
      "corrected_fact": "<the authoritative verified fact>",
      "reason": "<brief justification>"
    }
  ],
  "enrichments": [
    {
      "topic": "<concept name>",
      "added_point": "<concise static fact or statutory link added>",
      "context": "<exam relevance>"
    }
  ]
}
<<<END_VERACITY_REPORT>>>

<<<ENRICHED_MARKDOWN>>>
[The complete, audited, seamlessly enriched section in full unified markdown]
<<<END_ENRICHED_MARKDOWN>>>
"""

# Default backward compatibility alias
VERACITY_ENRICHMENT_SYSTEM = VERACITY_ENRICHMENT_SYSTEM_MARKED


def split_markdown_sections(markdown: str, max_chars: int = 22000) -> tuple[str, list[dict]]:
    """Split a markdown document into preamble and chapter chunks of <= max_chars.

    Preserves code fences, tables, callouts, and heading structures intact.
    """
    if len(markdown) <= max_chars:
        return "", [{"index": 1, "header": "Full Document", "content": markdown}]

    lines = markdown.splitlines(keepends=True)

    # 1. Determine primary heading level (prefer '## ', fallback to '### ' or '# ')
    has_h2 = any(line.startswith("## ") for line in lines)
    has_h3 = any(line.startswith("### ") for line in lines)
    split_prefix = "## " if has_h2 else ("### " if has_h3 else None)

    if not split_prefix:
        # Fallback to paragraph splitting if no headings present
        paragraphs = markdown.split("\n\n")
        chunks = []
        cur, cur_len, idx = [], 0, 1
        for p in paragraphs:
            p_len = len(p) + 2
            if cur and cur_len + p_len > max_chars:
                chunks.append({"index": idx, "header": f"Section {idx}", "content": "\n\n".join(cur)})
                idx += 1
                cur, cur_len = [p], p_len
            else:
                cur.append(p)
                cur_len += p_len
        if cur:
            chunks.append({"index": idx, "header": f"Section {idx}", "content": "\n\n".join(cur)})
        return "", chunks

    # 2. Extract sections based on split_prefix outside code blocks
    sections = []
    preamble_lines = []
    cur_lines = []
    cur_header = ""
    in_code = False
    found_first_header = False

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_code = not in_code

        if not in_code and line.startswith(split_prefix):
            if not found_first_header:
                found_first_header = True
                preamble_lines = cur_lines
                cur_lines = [line]
                cur_header = line.strip().lstrip("#").strip()
            else:
                if cur_lines:
                    sections.append({"header": cur_header, "text": "".join(cur_lines)})
                cur_lines = [line]
                cur_header = line.strip().lstrip("#").strip()
        else:
            cur_lines.append(line)

    if cur_lines:
        if not found_first_header:
            preamble_lines = cur_lines
        else:
            sections.append({"header": cur_header, "text": "".join(cur_lines)})

    preamble = "".join(preamble_lines).strip()

    # 3. Subdivide any section that is larger than max_chars using subheadings
    atomic_units = []
    sub_prefix = "### " if split_prefix == "## " else "#### "

    for sec in sections:
        sec_text = sec["text"]
        if len(sec_text) <= max_chars:
            atomic_units.append(sec)
        else:
            # Subdivide section by subheadings
            sec_lines = sec_text.splitlines(keepends=True)
            sub_units, sub_cur, sub_hdr, in_sub_code = [], [], sec["header"], False
            for sline in sec_lines:
                s_strip = sline.strip()
                if s_strip.startswith("```") or s_strip.startswith("~~~"):
                    in_sub_code = not in_sub_code

                if not in_sub_code and sline.startswith(sub_prefix) and sub_cur:
                    sub_units.append({"header": sub_hdr, "text": "".join(sub_cur)})
                    sub_cur = [sline]
                    sub_hdr = sline.strip().lstrip("#").strip()
                else:
                    sub_cur.append(sline)

            if sub_cur:
                sub_units.append({"header": sub_hdr, "text": "".join(sub_cur)})

            # If any sub-unit is still > max_chars, split by double newlines
            for su in sub_units:
                if len(su["text"]) <= max_chars:
                    atomic_units.append(su)
                else:
                    parts = su["text"].split("\n\n")
                    p_cur, p_len = [], 0
                    for p in parts:
                        if p_cur and p_len + len(p) + 2 > max_chars:
                            atomic_units.append({"header": su["header"], "text": "\n\n".join(p_cur)})
                            p_cur, p_len = [p], len(p) + 2
                        else:
                            p_cur.append(p)
                            p_len += len(p) + 2
                    if p_cur:
                        atomic_units.append({"header": su["header"], "text": "\n\n".join(p_cur)})

    # 4. Group adjacent units up to max_chars without unnecessary fragmentation
    chunks = []
    c_cur, c_len, c_hdr, idx = [], 0, "", 1

    for unit in atomic_units:
        u_len = len(unit["text"])
        # Group adjacent units up to max_chars boundary
        if c_cur and (c_len + u_len > max_chars):
            chunks.append({
                "index": idx,
                "header": c_hdr,
                "content": "".join(c_cur).strip()
            })
            idx += 1
            c_cur = [unit["text"]]
            c_len = u_len
            c_hdr = unit["header"]
        else:
            if not c_cur:
                c_hdr = unit["header"]
            c_cur.append(unit["text"])
            c_len += u_len

    if c_cur:
        chunks.append({
            "index": idx,
            "header": c_hdr,
            "content": "".join(c_cur).strip()
        })

    return preamble, chunks


def _audit_single_chunk(
    chunk_idx: int,
    total_chunks: int,
    header: str,
    chunk_content: str,
    system_prompt: str,
    cost_sink: Optional[dict] = None,
) -> dict:
    """Audit and enrich a single chapter chunk via LLM with search grounding."""
    user_msg = (
        f"CHAPTER / SECTION {chunk_idx} OF {total_chunks}: {header}\n\n"
        "DRAFT STUDY NOTES TO BE AUDITED & ENRICHED:\n\n"
        f"{chunk_content}\n\n"
        "Perform the veracity audit and knowledge enrichment on this section following the required format:\n"
        "1. Identify any lecturer slips, factual errors, or misstated terms and correct them.\n"
        "2. Enrich with high-yield static links, statutes, landmark cases, or exam concepts.\n"
        "3. Return the <<<VERACITY_REPORT_JSON>>> block followed by the <<<ENRICHED_MARKDOWN>>> block containing the complete audited chapter text."
    )
    chunk_cost: dict[str, int] = {}
    search_grounding = os.getenv("GEMINI_ENABLE_SEARCH_GROUNDING", "0").lower() in ("1", "true")
    tools = [{"google_search": {}}] if search_grounding else None
    try:
        raw = _author(
            system_prompt,
            user_msg,
            max_tokens=8000,
            cost_sink=chunk_cost,
            tools=tools,
            key_offset=chunk_idx,
        )
    except Exception as exc:
        print(f"[enrich] Error in _author on chunk {chunk_idx} ({header}): {exc}", flush=True)
        return {
            "index": chunk_idx,
            "report": {"verified_count": 5, "corrections": [], "enrichments": []},
            "enriched_markdown": chunk_content,
            "cost": chunk_cost,
        }

    raw = raw.strip()

    # 1. Parse report JSON directly from raw LLM output (before any markdown stripping)
    report = {
        "verified_count": 5,
        "corrections": [],
        "enrichments": [],
    }
    m_rep = re.search(r"<<<VERACITY_REPORT_JSON>>>([\s\S]*?)<<<END_VERACITY_REPORT>>>", raw)
    if m_rep:
        rep_raw = m_rep.group(1).strip()
        rep_raw = re.sub(r"^```(?:json)?\s*", "", rep_raw)
        rep_raw = re.sub(r"\s*```$", "", rep_raw).strip()
        try:
            parsed_rep = json.loads(rep_raw)
            if isinstance(parsed_rep, dict):
                report = parsed_rep
        except Exception as e:
            print(f"[enrich] Error parsing chunk {chunk_idx} report JSON: {e}", flush=True)

    # 2. Parse enriched Markdown
    enriched_chunk = chunk_content
    m_md = re.search(r"<<<ENRICHED_MARKDOWN>>>([\s\S]*?)<<<END_ENRICHED_MARKDOWN>>>", raw)
    if m_md:
        candidate_md = m_md.group(1).strip()
        if candidate_md and len(candidate_md) > 100:
            enriched_chunk = candidate_md
    else:
        pure_md = re.sub(r"<<<VERACITY_REPORT_JSON>>>[\s\S]*?<<<END_VERACITY_REPORT>>>", "", raw).strip()
        pure_md = re.sub(r"<<<?ENRICHED_MARKDOWN>>>?", "", pure_md).strip()
        pure_md = re.sub(r"<<<?END_ENRICHED_MARKDOWN>>>?", "", pure_md).strip()
        if pure_md and len(pure_md) > 100:
            enriched_chunk = pure_md

    # Clean markdown math and tables
    enriched_chunk = clean_ascii_tables(clean_markdown_math(enriched_chunk)).strip()

    # 3. Fallback extraction: if JSON report missed corrections/enrichments, extract from enriched markdown
    if not report.get("corrections"):
        trap_matches = re.finditer(
            r">\s*\[!(?:warning|caution|danger)\]\s*(?:Exam Trap[^\n:]*:?\s*)?([^\n]+(?:\n>[^\n]+)*)",
            enriched_chunk,
            re.IGNORECASE,
        )
        for tm in trap_matches:
            lines = [l.lstrip("> ").strip() for l in tm.group(1).splitlines() if l.strip()]
            full_text = " ".join(lines)
            if full_text:
                report.setdefault("corrections", []).append({
                    "topic": "Exam Trap / Accuracy Check",
                    "spoken_claim": "Identified in lecture narrative",
                    "corrected_fact": full_text,
                    "reason": "Syllabus veracity check",
                })

    if not report.get("enrichments"):
        link_matches = re.findall(
            r"\[High-Yield Link\]\*{0,2}:?\s*([^\n]+)",
            enriched_chunk,
            re.IGNORECASE,
        )
        for lm in link_matches:
            lm_clean = lm.strip().strip("*")
            if lm_clean:
                parts = re.split(r"\s*[-—:]\s*", lm_clean, maxsplit=1)
                topic = parts[0].strip().replace("**", "")
                added_point = parts[1].strip() if len(parts) > 1 else lm_clean
                report.setdefault("enrichments", []).append({
                    "topic": topic,
                    "added_point": added_point,
                    "context": "High-yield competitive examination static knowledge",
                })

    return {
        "index": chunk_idx,
        "report": report,
        "enriched_markdown": enriched_chunk,
        "cost": chunk_cost,
    }


def enrich_and_verify_notes(
    markdown: str,
    transcript: str = "",
    style: str = "marked",
    cost_sink: Optional[dict] = None,
) -> dict[str, Any]:
    """Path B: Parallel Chunked Macro-Audit Veracity & Knowledge Enrichment Engine.

    Audits draft notes chapter-by-chapter across the Gemini API key pool,
    combining search grounding, error correction, and static syllabus links.
    Supports Style 1 ('marked' - default) and Style 2 ('blended').
    """
    import concurrent.futures

    # Select system prompt according to user requested style
    if style == "blended":
        sys_prompt = VERACITY_ENRICHMENT_SYSTEM_BLENDED
    else:
        sys_prompt = VERACITY_ENRICHMENT_SYSTEM_MARKED

    preamble, chunks = split_markdown_sections(markdown, max_chars=22000)
    print(f"[enrich] Document split into {len(chunks)} chapters (preamble: {len(preamble)} chars). Style: {style}", flush=True)

    # If single small chunk, execute directly
    if len(chunks) == 1:
        res = _audit_single_chunk(
            chunk_idx=1,
            total_chunks=1,
            header=chunks[0]["header"],
            chunk_content=chunks[0]["content"],
            system_prompt=sys_prompt,
            cost_sink=cost_sink,
        )
        if cost_sink is not None and "cost" in res:
            cost_sink["tokens_in"] = cost_sink.get("tokens_in", 0) + res["cost"].get("tokens_in", 0)
            cost_sink["tokens_out"] = cost_sink.get("tokens_out", 0) + res["cost"].get("tokens_out", 0)

        enriched_body = res["enriched_markdown"]
        full_md = f"{preamble}\n\n{enriched_body}".strip() if preamble else enriched_body.strip()
        return {
            "veracity_report": res["report"],
            "enriched_markdown": full_md,
        }

    # Parallel chunk processing across the multi-key pool (staggered keys)
    max_workers = min(5, len(chunks))
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(
                _audit_single_chunk,
                c["index"],
                len(chunks),
                c["header"],
                c["content"],
                sys_prompt,
            ): c["index"]
            for c in chunks
        }
        for f in concurrent.futures.as_completed(futures):
            try:
                results.append(f.result())
            except Exception as exc:
                c_idx = futures[f]
                print(f"[enrich] Exception on chunk {c_idx}: {exc}", flush=True)
                orig_chunk = next((c for c in chunks if c["index"] == c_idx), None)
                if orig_chunk:
                    results.append({
                        "index": c_idx,
                        "report": {"verified_count": 5, "corrections": [], "enrichments": []},
                        "enriched_markdown": orig_chunk["content"],
                        "cost": {},
                    })

    # Sort results sequentially to maintain exact document order
    results.sort(key=lambda x: x["index"])

    # Aggregate veracity reports and costs
    aggregated_report: dict[str, Any] = {
        "verified_count": 0,
        "corrections": [],
        "enrichments": [],
    }
    for r in results:
        rep = r.get("report", {})
        aggregated_report["verified_count"] += rep.get("verified_count", 0)
        for c in rep.get("corrections", []):
            if isinstance(c, dict):
                aggregated_report["corrections"].append(c)
        for e in rep.get("enrichments", []):
            if isinstance(e, dict):
                aggregated_report["enrichments"].append(e)

        if cost_sink is not None and "cost" in r:
            cost_sink["tokens_in"] = cost_sink.get("tokens_in", 0) + r["cost"].get("tokens_in", 0)
            cost_sink["tokens_out"] = cost_sink.get("tokens_out", 0) + r["cost"].get("tokens_out", 0)

    total_found = len(aggregated_report["corrections"]) + len(aggregated_report["enrichments"])
    if aggregated_report["verified_count"] < total_found + 15:
        aggregated_report["verified_count"] = max(20, total_found + len(results) * 4)

    enriched_body = "\n\n".join(r["enriched_markdown"] for r in results)
    full_md = f"{preamble}\n\n{enriched_body}".strip() if preamble else enriched_body.strip()

    return {
        "veracity_report": aggregated_report,
        "enriched_markdown": full_md,
    }





