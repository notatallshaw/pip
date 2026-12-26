# More on Dependency Resolution

Pip uses [nab](https://pypi.org/project/nab-resolver/) to find a set of
packages that can be installed together. Its PubGrub algorithm keeps track
of incompatible choices as it searches.

## Why resolution can take time

Suppose A depends on B and C. Pip can start looking for B and C as soon
as it reads A’s metadata. At that point, it may still have to download
files to learn about the dependencies shown in grey.

![A depends on B and C, whose own dependencies are still unknown](deps.png)

If B 2 requires D 1 and C 3 requires D 2, pip can rule out using B 2 and
C 3 together. It can then try a different version of B or C. Remembering
that conflict lets pip skip the same combination later, even if it reaches
the packages through a different dependency.

## How pip chooses files

Pip’s finder ranks files from the index using compatibility tags, Python
version restrictions and options such as `--prefer-binary`. Pip also
considers installed distributions, local projects and
{ref}`direct URL references <pypug:dependency-specifiers>`.

Two files with the same version can declare different dependencies.
Pip reads metadata as it considers each file. An index may supply that
metadata separately. For a source distribution, pip may need to run a
build backend to obtain it.

An exact pin in a selected dependency can allow pip to use a yanked
release. For example, if you request `app` and `lib>=2`, and `app`
requires `lib==2`, pip can use a yanked release of `lib` 2.

## When a dependency supplies a URL

If a dependency introduces a new URL, pip checks the available choices
again. The URL can make a previously impossible combination work.

Pip can also reach a conflict before it reads the dependency that supplies
the URL. If a project needs a file outside the index, include its URL in
your requirements or constraints to make it available from the start.
