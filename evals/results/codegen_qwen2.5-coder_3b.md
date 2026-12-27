Model: `qwen2.5-coder:3b`, temperature 0. Each answer was run against the real pinned package.

| Setup | Tasks passed | Rate |
|---|---|---|
| Model alone | 11 / 18 | 61% |
| + docs | 8 / 18 | 44% |
| + checker and repair | 11 / 18 | 61% |
| + docs, checker and repair | 8 / 18 | 44% |

| Task | Model alone | + docs | + checker and repair | + docs, checker and repair |
|---|---|---|---|---|
| pandas2-append | pass | pass | pass | pass |
| pandas2-iter | pass | fail | pass | fail |
| pandas2-badlines | fail | fail | fail | fail |
| pandas1-map | pass | pass | pass | pass |
| pydantic2-validator | pass | fail | pass | fail |
| pydantic1-dump | pass | pass | pass | pass |
| pydantic1-validator | pass | pass | pass | pass |
| pydantic1-json | pass | fail | pass | fail |
| numpy2-names | pass | pass | pass | pass |
| numpy2-stack | pass | pass | pass | pass |
| networkx3-graph | pass | fail | pass | fail |
| networkx3-info | pass | pass | pass | pass |
| sklearn-encoder | fail | pass | fail | pass |
| sklearn-rmse | fail | fail | fail | fail |
| httpx-proxy | fail | fail | fail | fail |
| httpx-app | fail | fail | fail | fail |
| sqlalchemy2-query | fail | fail | fail | fail |
| marshmallow4-default | fail | fail | fail | fail |
