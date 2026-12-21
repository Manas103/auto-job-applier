# Setting up on another machine

Smart Apply lives in the private repository `alexdoe-dev/auto-job-applier-private` together with the pipeline.
The steps for both are in that repository's top-level `README.md`. For Smart Apply alone:
`pip install -r requirements.txt`, `python scripts/secrets_sync.py restore`, `python -m smartapply doctor`,
`python -m smartapply setup`. Before pushing, `python scripts/secrets_sync.py export`.
