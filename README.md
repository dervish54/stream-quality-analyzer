# Stream Quality Analyzer

**One manager, up to ten creators, roughly 30 hours of new video a day.** I built a system that turns multilingual livestreams into a Russian management report and coaching in the creator’s language.

## Why I built it

I joined an international influencer agency as a project manager. Managers reviewed recordings by hand, often in languages they did not speak. The backlog left them little time to coach creators. Missed broadcasts, prohibited claims and invitations to competing services could go unnoticed.

I worked with the team to define what a reviewer needed to see, then built the recording intake, analysis and reporting workflow. After each processed stream, the manager could go straight to the moments that needed attention. The creator received specific actions for the next broadcast.

Several managers used the system. The agency accelerated recruitment as routine review took less of their time. The daily volume above describes the workload of a fully staffed manager. It is not a measured time saving.

## Two reviews from the same workflow

| | Needs improvement | Moderate performer |
|---|---:|---:|
| Excerpt length | 25:14 | 9:51 |
| Opportunities without a follow-up | 3 of 9 | 0 of 11 |
| Calls to action classified as complete | 2 of 5 | 1 of 4 |
| Longest gap in audience contact | 6:48 | 1:05 |
| Manager summary in Russian | [View HTML](https://dervish54.github.io/stream-quality-analyzer/examples/needs-improvement/manager.html) | [View HTML](https://dervish54.github.io/stream-quality-analyzer/examples/moderate-performer/manager.html) |
| Creator feedback | [Spanish](https://dervish54.github.io/stream-quality-analyzer/examples/needs-improvement/coach-es.html) · [Russian](https://dervish54.github.io/stream-quality-analyzer/examples/needs-improvement/coach-ru.html) | [Spanish](https://dervish54.github.io/stream-quality-analyzer/examples/moderate-performer/coach-es.html) · [Russian](https://dervish54.github.io/stream-quality-analyzer/examples/moderate-performer/coach-ru.html) |
| Redacted workbooks | [Download XLSX](https://dervish54.github.io/stream-quality-analyzer/examples/needs-improvement/report.xlsx) | [Download XLSX](https://dervish54.github.io/stream-quality-analyzer/examples/moderate-performer/report.xlsx) |

The first creator left three opportunities unused. The second kept the conversation moving but often skipped part of the invitation. These are different coaching needs. The labels describe the excerpts only. The samples differ in length and do not establish an overall ranking.

| Manager view · Needs improvement | Creator view · Moderate performer |
|---|---|
| ![Russian manager report](docs/examples/needs-improvement/manager.png) | ![Spanish creator feedback](docs/examples/moderate-performer/coach-es.png) |

Each report opens in the browser. Use the links at the top to switch between the manager summary and coaching in Spanish or Russian, or download the workbook.

### Reading the examples

I used anonymized Spanish transcript excerpts and Luna with medium reasoning. I combined the classification tasks into one request per excerpt, then used the project's metric calculations, manager and coach generators and Python workbook builder. The public copies omit original speech, private references and video scores. Coaching examples in the source tree are fictional.

The phone walkthroughs are AI reconstructions, retouched for publication. They illustrate what a reviewer might see. They were never used to score the original broadcasts. A text classification cannot establish that a creator showed every step on screen.

The workbooks model the historical subscription and fallback pricing assumptions. [Cost assumptions and reference rates](https://dervish54.github.io/stream-quality-analyzer/examples/costs.html) explain the estimates. No live client data, Google Sheets or Telegram destinations are linked.

## Production workflow

```mermaid
flowchart LR
    A[Drive scanner] --> B[File-backed job queue]
    B --> C[Worker]
    C --> D[Fireflies transcript]
    D --> E[Speech and event analysis]
    D --> F[Compliance checks]
    E --> G[Python metrics]
    E --> H[Timestamped frame selection]
    C --> H
    H --> I[Vision analysis]
    G --> J[Validated artifacts]
    I --> J
    F --> J
    J --> K[Excel and Google Sheets]
    J --> L[Manager report]
    J --> M[Creator coaching]
    L --> N[Telegram]
    M --> N
```

| Engineering question | Implementation |
|---|---|
| How does an interrupted job resume? | [Job state](stream_quality/job_store.py) and [worker](stream_quality/worker.py) |
| Can a reviewer trace a finding? | [Row-level annotations](stream_quality/analysis.py), [frame selection](stream_quality/visual_cta.py) and [evidence checks](stream_quality/delivery_proof.py) |
| How are outputs checked before delivery? | [Pipeline validation](stream_quality/pipeline.py) and [offline tests](scripts/) |
| How do the two audiences get different advice? | [Manager report](stream_quality/manager_report.py) and [multilingual coaching](stream_quality/coach_report.py) |

## Operations

The example configuration is disabled. The scanner establishes a baseline on first use. Live processing requires private credentials, recording access, transcription, inference, image hosting and delivery services. It can transmit media and reports to those services. Keep deployment settings outside version control.

[Example configuration](stream_quality_config.example.json) · [Offline CI](.github/workflows/) · [License](LICENSE)

