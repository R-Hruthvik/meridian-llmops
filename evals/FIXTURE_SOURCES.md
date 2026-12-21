# Retrieval Fixtures

Golden retrieval corpus for `evals/eval_retrieval.py` and
`scripts/retrieval_check.py`. These are copies of public documentation pages,
one section each, kept unchanged so the 50-case golden dataset in
`evals/golden_dataset.json` stays reproducible.

| Fixture | Source |
|---|---|
| `01_fastapi_guide.md` | https://fastapi.tiangolo.com/tutorial/first-steps/ |
| `02_qdrant_vector_db.md` | https://qdrant.tech/documentation/quickstart/ |
| `03_litellm_proxy_quickstart.md` | https://docs.litellm.ai/docs/proxy/docker_quick_start |
| `04_litellm_provider_keys.md` | https://docs.litellm.ai/docs/set_keys |

Each fixture's second line records its original URL. Content belongs to the
respective upstream projects and is included only as test data.
