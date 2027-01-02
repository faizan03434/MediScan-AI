# Bilal integration history

[PR #14](https://github.com/faizan03434/MediScan-AI/pull/14) proposes `Bilal` into `main`. This snapshot records the incoming branch immediately before the evidence correction.

## Integrated pull requests

GitHub reports each PR below merged into `Bilal`. Git confirms every integration merge is an ancestor of the snapshot and its second parent is the listed feature head. The head identifies the contribution. The merge identifies where it entered the integration history.

| PR | Purpose | Feature branch | Head SHA | Integration merge SHA |
| --- | --- | --- | --- | --- |
| [#9](https://github.com/faizan03434/MediScan-AI/pull/9) | Five-class skin evaluation and restricted demo | `feat/controlled-skin-evaluation` | `482be2d9ed1308704bb7d831411032ce5b914314` | `2b2d901e4c43b62fa883107dc2d5a5f5ca2ec866` |
| [#10](https://github.com/faizan03434/MediScan-AI/pull/10) | Conjunctiva segmentation and paired Hb research | `feat/anemia-grouped-roi-research` | `e8fdb94ff63fc78a7171afa934426973dd1faf45` | `9f6ae11acd48d40de0a1c7e872c26e18200dc182` |
| [#11](https://github.com/faizan03434/MediScan-AI/pull/11) | Wound masks, restricted demo and 256 px replay | `feat/wound-research` | `38ad245a49d0a51c275bdef4da77af84bcae6f53` | `d42768d03973d8d7bc7dde8cf571cd05b28eb14b` |
| [#12](https://github.com/faizan03434/MediScan-AI/pull/12) | Doctor-only navigation and query guards | `fix/mobile-doctor-roles` | `8dd32bc4844756a86f0b87fe0a8a25f85ca2f225` | `a8243a258e08f231fb3d0aeec43c9218da3081ad` |
| [#13](https://github.com/faizan03434/MediScan-AI/pull/13) | Module evidence guide and wound comparison | `docs/module-evidence` | `b13c00486b77b6fa40b19d298160778fa2b9eb1f` | `3f6ceab66c6d3e62a64e9b223433db41a5d03d35` |

The merge `a0ca69e` brought `main` into the integration history. Then #12, #13 and #11 entered in that order. These merges into Bilal do not establish that #14 has merged into main.

## Complete incoming log

Output of `git log --oneline main..Bilal` at the reviewed base `5507048edd9bf74834ecbb6efa284ec8668073ee` and head `0d155143a9c21594afa4d2a7152846dd5cd0b9dd` (22 commits). Use these two SHAs in place of the branch names to reproduce this snapshot.

```text
0d15514 docs: add verification and proposal alignment guides and refresh README
d42768d Merge PR #11: wound research, demo, calibration and 256px replay
3f6ceab Merge PR #13: explain module evidence and research limits
a8243a2 Merge PR #12: gate doctor routes and data queries by role
a0ca69e Merge origin/main into Bilal for final integration
b13c004 docs: record verified wound 256px replay in module evidence
38ad245 docs(wound): clarify zero-overlap includes empty prediction
e3f30b7 Verify wound 256px replay and normalize bundle source hash
bfa8e34 Block placeholder patient and visit identifiers in stage audits
52cd36d Reject malformed stage records and duplicate demo uploads, restrict audit logs
ca10d4c Explain module evidence, research limits and Bilal setup
8dd32bc Gate doctor routes and data queries by role while preserving patient consent
ba8218e feat(wound): add fail-closed stage readiness audit
94e03f9 Add restricted wound segmentation demo, calibrated fixtures and paired 256px study
9f6ae11 Merge pull request #10 from faizan03434/feat/anemia-grouped-roi-research
e8fdb94 feat(anemia): qualify paired ROI and Hb research with gated segmentation
2b2d901 Merge pull request #9 from faizan03434/feat/controlled-skin-evaluation
482be2d feat: add controlled five-class skin research evaluation demo
e68911a Merge pull request #8 from faizan03434/docs/update-model-verification-tracker
5d776c9 docs: update model verification tracker and project status
4c9ad87 docs: redesign README around MediScan AI project vision
ff117d4 docs: professionalize project README and documentation
```

The documentation commit introducing this file follows the snapshot. To include it and any later changes, fetch both branches and run `git log --oneline origin/main..origin/Bilal`.
