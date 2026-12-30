# Rehearsal on 24 other bugs

The newest run of each bug in `data/rehearsal_24.txt`. The engine was still being changed,
so the versions differ. `officially_right` was added to each patch after the run; the engine
never saw it. What was learned is in [DESIGN.md](../../DESIGN.md#rehearsal-on-other-bugs).

| Bug | Chosen patch right | Right patches | Confidence | Finished | Engine |
|---|---|---|---|---|---|
| astropy__astropy-12907 | yes | 1 of 5 | high | yes | 137e142 |
| astropy__astropy-6938 | yes | 5 of 5 | low | yes | 137e142 |
| matplotlib__matplotlib-22711 | no | 0 of 6 | low | yes | 137e142 |
| matplotlib__matplotlib-25433 | no | 0 of 6 | medium | yes | 137e142 |
| mwaskom__seaborn-2848 | no | 3 of 6 | medium | yes | 137e142 |
| mwaskom__seaborn-3190 | yes | 2 of 5 | high | yes | 137e142 |
| pydata__xarray-3364 | no | 1 of 6 | low | yes | 137e142 |
| pydata__xarray-4094 | no | 0 of 6 | medium | yes | 137e142 |
| pydata__xarray-4248 | no | 0 of 6 | high | yes | 137e142 |
| pylint-dev__pylint-7080 | no | 0 of 6 | medium | yes | 90b563b |
| pylint-dev__pylint-7993 | yes | 4 of 5 | high | yes | 90b563b |
| pytest-dev__pytest-11143 | yes | 5 of 5 | high | yes | 90b563b |
| pytest-dev__pytest-11148 | yes | 4 of 6 | medium | yes | 90b563b |
| pytest-dev__pytest-5413 | no | 0 of 6 | medium | yes | b95d387 |
| pytest-dev__pytest-7168 | no | 0 of 6 | low | yes | b95d387 |
| pytest-dev__pytest-7432 | yes | 1 of 2 | medium | no | b95d387 |
| pytest-dev__pytest-8365 | no | 0 of 6 | medium | no | b95d387 |
| pytest-dev__pytest-8906 | no | 0 of 6 | medium | yes | b95d387 |
| scikit-learn__scikit-learn-12471 | yes | 5 of 5 | high | yes | 137e142 |
| scikit-learn__scikit-learn-14894 | yes | 5 of 5 | high | yes | 137e142 |
| sphinx-doc__sphinx-7686 | no | 0 of 6 | medium | yes | 137e142 |
| sphinx-doc__sphinx-8506 | no | 0 of 5 | high | yes | 137e142 |
| sphinx-doc__sphinx-8713 | yes | 6 of 6 | medium | yes | 137e142 |
| sphinx-doc__sphinx-8801 | yes | 1 of 6 | medium | yes | 137e142 |

Chosen patch right: 11 of 24. Some patch right: 13 of 24.
