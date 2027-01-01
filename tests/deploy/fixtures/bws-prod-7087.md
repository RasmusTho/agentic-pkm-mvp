# PROD predecessor of the channel boot retry

These are the launcher and admission reader that #7087 completed, before #7141 changed
the launcher. The purpose and limits are those of [the #7059 fixture](bws-prod-7059.md).

To regenerate, run its script with this commit and the output name `bws-prod-7087.zip`:
`2318505dfc1d7c5e365e357715af60bcf91a1616`.

| Member | SHA-256 of Git blob contents |
| --- | --- |
| `scripts/postgres_deploy_service.py` | `a2818c8fdf29f3d57f28d45c925dbafad97c69dc97bc13c6517cd94cc1541c65` |
| `app/ops/bws_installation_admission.py` | `4b54bdf9bba745f812365271f7386b7082dbb8d47ad0735f78fdc55d23e775fd` |
