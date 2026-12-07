# More on dependency resolution

Pip works out which package versions can be installed together. When an
earlier choice conflicts with a dependency, pip can go back and try a
different version. This is called backtracking.

## Why resolution can take time

- The number of possible combinations grows as packages add versions and
  dependencies.
- Pip reads dependencies as it considers files. An index can supply metadata
  separately. Otherwise, pip may need to download the wheel or ask a build
  backend to prepare metadata for a source distribution.
- A dependency can rule out choices pip has already explored. For example,
  pip may try several versions of B before it reads that A requires
  `B==1.0`.

## What each part of pip does

| Part                 | Work                                                                                                                                                                      |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Finder               | Lists index files and ranks them using compatibility tags, Python version and options such as `--prefer-binary`.                                                          |
| Metadata preparation | Reads dependencies for the files pip tries. For a local source tree, pip can ask the build backend for the name and version as well.                                      |
| Resolver             | Uses [nab](https://pypi.org/project/nab/)'s PubGrub solver to find compatible files. It learns from conflicts so it can rule out incompatible choices when it backtracks. |

Pip also considers installed packages, local projects and {ref}`direct URL references <pypug:dependency-specifiers>`. Two files with the same version
can declare different dependencies. Pip can choose a different file at the
same version, including when the installed copy cannot satisfy the request.

The grey nodes in this diagram show dependencies pip may still need to read
when it first chooses between B and C.

![](deps.png)

## Direct URLs and yanked files

- An input requirement, a constraint or a dependency of a selected file can
  authorize a direct URL.
- A yanked file needs an exact pin. Pip can use a permitted yanked file when
  matching non-yanked files conflict with other requirements.
  It can make that choice before reading a dependency that would reveal
  another non-yanked source.

Resolution can end before unread dependencies make another source available.
Suppose you request `dep>=2` and `bridge`. The index lists only `dep` 1, and
`bridge` declares a URL for `dep` 3. If pip checks the index for `dep` first,
it can report a conflict before reading `bridge`. Including the URL for
`dep` 3 in your input makes that file available from the start.
