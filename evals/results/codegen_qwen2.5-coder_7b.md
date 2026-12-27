Model: `qwen2.5-coder:7b`, temperature 0. Each answer was run against the real pinned package.

| Setup | Tasks passed | Rate |
|---|---|---|
| Model alone | 13 / 18 | 72% |
| + docs | 13 / 18 | 72% |
| + checker and repair | 15 / 18 | 83% |
| + docs, checker and repair | 15 / 18 | 83% |

| Task | Model alone | + docs | + checker and repair | + docs, checker and repair |
|---|---|---|---|---|
| pandas2-append | pass | pass | pass | pass |
| pandas2-iter | pass | pass | pass | pass |
| pandas2-badlines | fail | fail | fail | fail |
| pandas1-map | pass | pass | pass | pass |
| pydantic2-validator | pass | pass | pass | pass |
| pydantic1-dump | pass | pass | pass | pass |
| pydantic1-validator | pass | pass | pass | pass |
| pydantic1-json | pass | pass | pass | pass |
| numpy2-names | pass | pass | pass | pass |
| numpy2-stack | pass | pass | pass | pass |
| networkx3-graph | pass | pass | pass | pass |
| networkx3-info | pass | pass | pass | pass |
| sklearn-encoder | fail | pass | pass | pass |
| sklearn-rmse | pass | fail | pass | pass |
| httpx-proxy | fail | fail | pass | pass |
| httpx-app | fail | fail | fail | fail |
| sqlalchemy2-query | pass | pass | pass | pass |
| marshmallow4-default | fail | fail | fail | fail |
