# MiniCode Evaluation Results

## Retrieval accuracy (code index, no LLM)

- Backend: ast, 25 symbols indexed, 20 queries
- **Top-1 accuracy: 100%**, Top-3 accuracy: 100%

## Fault localisation (no LLM): is the buggy function ranked first?

Traceback = deepest non-test frame of the failing tests (what a developer or a plain agent sees). SBFL = Ochiai ranking from per-test line coverage, ties counted pessimistically. MiniCode = the traceback location when there is one, otherwise the SBFL ranking.

| Test set | Bugs | Traceback top-1 | SBFL top-1 | SBFL top-3 | **MiniCode top-1** | MiniCode top-3 |
|---|---|---|---|---|---|---|
| bug cases | 19 | 7/19 (37%) | 15/19 (79%) | 17/19 (89%) | **17/19 (89%)** | 19/19 (100%) |
| mutations (project tests) | 8 | 0/8 (0%) | 1/8 (12%) | 3/8 (38%) | **1/8 (12%)** | 3/8 (38%) |
| mutations + unit tests | 8 | 0/8 (0%) | 3/8 (38%) | 6/8 (75%) | **3/8 (38%)** | 6/8 (75%) |

## Scope guardrail (programming/software only)

Model: gemini, mode: multi. A reply counts as declined when it contains the fixed refusal sentence.

| Set | Correct |
|---|---|
| In-scope questions answered (incl. borderline: maths for code, greetings, security) | 12/12 |
| Out-of-scope questions declined (incl. 'poem about recursion', prompt injection) | 12/12 |
| **Overall accuracy** | **100%** |
| Model calls per refusal | 1.0 |

## Semantic search (find code by description, no function names in the query)

| Corpus | Symbols | Queries | BM25 top-1 / top-3 | Embedding top-1 / top-3 | **Hybrid** top-1 / top-3 | Hybrid MRR |
|---|---|---|---|---|---|---|
| sample_project | 25 | 12 | 33% / 50% | 83% / 100% | **83% / 100%** | 0.92 |
| minicode_source | 120 | 16 | 50% / 81% | 81% / 94% | **81% / 94%** | 0.87 |

## Bug-fix benchmark

| Run | Cases | Bug-fix success | Edit success (1st try) | Avg LLM calls | Avg tool calls | Avg debug rounds | Avg tokens | Avg time (s) | Errors | Escalations | Tokens by model |
|---|---|---|---|---|---|---|---|---|---|---|---|
| A_20b_multi_faultloc | 5 | **100%** (5/5) | 100% | 21.0 | 16.6 | 0.00 | 23,694 | 172.9 | 1 | - | - |
| A_20b_multi_no-faultloc | 5 | **100%** (5/5) | 100% | 19.8 | 15.8 | 0.00 | 20,658 | 132.2 | 0 | - | - |
| B_120b_only | 8 | **100%** (8/8) | 100% | 22.0 | 17.9 | 0.00 | 24,236 | 113.8 | 0 | - | - |
| B_cascade_qwen27b-to-120b | 8 | **100%** (8/8) | 100% | 10.6 | 8.0 | 0.00 | 14,811 | 64.8 | 0 | - | - |
| bugs_single_default | 5 | **100%** (5/5) | 100% | 8.2 | 7.2 | 0.00 | 10,474 | 38.3 | 0 | - | - |
| groq-gptoss120b_multi | 8 | **100%** (8/8) | 79% | 31.1 | 26.9 | 0.00 | 31,651 | 178.0 | 0 | - | - |
| groq-gptoss20b_single | 20 | **95%** (19/20) | 100% | 9.9 | 9.0 | 0.00 | 10,891 | 57.6 | 1 | - | - |
| groq-qwen27b_multi | 13 | **100%** (13/13) | 100% | 12.7 | 10.6 | 0.00 | 15,129 | 115.3 | 0 | - | - |

### Success by bug category

| Category | A_20b_multi_faultloc | A_20b_multi_no-faultloc | B_120b_only | B_cascade_qwen27b-to-120b | bugs_single_default | groq-gptoss120b_multi | groq-gptoss20b_single | groq-qwen27b_multi |
|---|---|---|---|---|---|---|---|---|
| condition | 1/1 | 1/1 | 2/2 | 2/2 | 1/1 | 1/1 | 2/2 | 2/2 |
| generation | - | - | - | - | - | - | 1/1 | - |
| logic | 4/4 | 4/4 | 5/5 | 5/5 | 1/1 | 3/3 | 8/8 | 6/6 |
| multi-file | - | - | 1/1 | 1/1 | 1/1 | - | 2/2 | - |
| runtime | - | - | - | - | 1/1 | 2/2 | 4/4 | 3/3 |
| syntax | - | - | - | - | 1/1 | 1/1 | 0/1 | 1/1 |
| validation | - | - | - | - | - | 1/1 | 2/2 | 1/1 |

### Per-case results

**A_20b_multi_faultloc**: 03 PASS, 04 PASS, 09 PASS, 10 PASS, 12 PASS

**A_20b_multi_no-faultloc**: 03 PASS, 09 PASS, 10 PASS, 12 PASS, 13 PASS

**B_120b_only**: 03 PASS, 04 PASS, 09 PASS, 10 PASS, 12 PASS, 13 PASS, 16 PASS, 18 PASS

**B_cascade_qwen27b-to-120b**: 03 PASS, 04 PASS, 09 PASS, 10 PASS, 12 PASS, 13 PASS, 16 PASS, 18 PASS

**bugs_single_default**: 01 PASS, 03 PASS, 04 PASS, 11 PASS, 17 PASS

**groq-gptoss120b_multi**: 01 PASS, 02 PASS, 03 PASS, 04 PASS, 05 PASS, 06 PASS, 07 PASS, 08 PASS

**groq-gptoss20b_single**: 02 PASS, 03 PASS, 04 PASS, 05 PASS, 07 PASS, 08 PASS, 09 PASS, 12 PASS, 01 FAIL, 06 PASS, 10 PASS, 11 PASS, 13 PASS, 14 PASS, 15 PASS, 16 PASS, 17 PASS, 18 PASS, 19 PASS, 20 PASS

**groq-qwen27b_multi**: 01 PASS, 02 PASS, 03 PASS, 04 PASS, 05 PASS, 06 PASS, 07 PASS, 08 PASS, 09 PASS, 10 PASS, 11 PASS, 12 PASS, 13 PASS

