# NOESIS — Final Documentation Package

| Deliverable | Files | Version |
|---|---|---|
| Major Project Report (thesis) | `NOESIS_Thesis_Major_Project_Report.docx` / `.pdf` | **December 2026** — 69 pages, mentor diary, 9 chapters + appendices A–C |
| Software Requirements Specification v1.0 | `NOESIS_SRS_v1.0.docx` / `.pdf` | October 2026 — 157 pages, 65 FRs, 33 NFRs, 18 use cases, 42 API operations |
| End-term presentation (UPES template) | `NOESIS_Final_Project_Presentation.pptx` / `.pdf` | October 2026 — 28 slides with speaker notes |
| Figures | `figures/` | October 2026 — 32 diagrams + 14 charts (PNG, 230 dpi) |
| Screenshots | `screenshots/` | October 2026 — 13 dashboard routes + Swagger UI |
| Evidence | `evidence/` (October) and `evidence/2026-12/` (December) | Test reports, coverage, API and auth scenarios, planner and library measurements |

## December 2026 update of the report

The report now describes the current system: LLM-driven agents with deterministic fallback, authentication on every resource route, the persistent knowledge base, the live dashboard, the functional-correctness evaluation harness and the NVIDIA Jetson Orin deployment. Every number is measured, derived or reported, and labelled as such; figures kept from the October build say so in their captions.

Changes made on request: the Head of Department / Cluster signature line was removed from the certificate; appendices C (API exchanges), D (configuration reference), F (reconciliation of earlier claims) and G (reproduction commands) were removed, and the former Appendix E is now Appendix C; the title page is dated December 2026; a mentor diary page (seven meetings, September–December 2026, with a signature space per meeting) follows the Acknowledgement; one dark-navy colour scheme replaces the mixed blues. Layout fixes: no blank or near-empty pages, the abstract and the list of abbreviations each fit on one page.

## Key measured results (December 2026)
- Backend: 378/378 tests pass; 74.6 % line coverage; strict mypy: no errors in 78 files.
- Frontend: Vitest 103/103; `tsc` 0 errors; ESLint 0 errors / 0 warnings (64 files).
- API: 57 operations; 42 require a JWT, including every resource operation; requests without a token get 401.
- Planner (no model): 50/50 SE-50 goals byte-identical over 3 runs; median 0.28 ms per plan; same plan id on Windows and Linux.
- Evaluation harness: grader accepts 164/164 HumanEval and 500/500 MBPP reference solutions.
- Jetson Orin 8 GB (JetPack 6), `qwen2.5-coder:3b`: 17.8 tokens/s; five-task HumanEval smoke test 4/5 (95 % CI 37.6–96.4 %, not an accuracy estimate).
- Pending: full HumanEval/MBPP baseline-vs-NOESIS runs (`deploy/jetson/test.sh eval`), memory ablation, power measurement.

## Notes
1. **When you open the `.docx` in Word**, accept "Update fields" when prompted: Word then recomputes the table of contents and the lists of figures and tables for its own pagination. The PDF already contains final page numbers.
2. **Reference metadata.** Page numbers and DOIs should be checked against the publishers' records.
