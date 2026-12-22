# Third-party notices

The container image redistributes the components below. Paths are inside the image. The project
itself is Apache-2.0 (`/licenses/LICENSE`).

## Java libraries (`/opt/awsrcf/jars`, unmodified from Maven Central)

| Component | Version | License | Source | Texts in the image |
| --- | --- | --- | --- | --- |
| randomcutforest-core | 4.4.0 | Apache-2.0 | https://github.com/aws/random-cut-forest-by-aws/tree/4.4.0-java | `/licenses/random-cut-forest/` |
| randomcutforest-parkservices | 4.4.0 | Apache-2.0 | https://github.com/aws/random-cut-forest-by-aws/tree/4.4.0-java | `/licenses/random-cut-forest/` |
| jackson-annotations | 2.18.13 | Apache-2.0 | https://github.com/FasterXML/jackson-annotations | `META-INF/` in the jar |
| jackson-core | 2.18.13 | Apache-2.0, bundles MIT and BSD-2-Clause code | https://github.com/FasterXML/jackson-core | `META-INF/` in the jar |
| jackson-databind | 2.18.13 | Apache-2.0 | https://github.com/FasterXML/jackson-databind | `META-INF/` in the jar |

The NOTICE of Random Cut Forest reads:

> RandomCutForest
> Copyright 2019 Amazon.com, Inc. or its affiliates. All Rights Reserved.

## Java runtime (`/opt/awsrcf/jre`)

Eclipse Temurin 21.0.13.1+2, reduced with `jlink` to the `java.base` module.
License: GPL-2.0-only WITH Classpath-exception-2.0. The texts and the notices of the code inside
OpenJDK are in `/opt/awsrcf/jre/legal/`, the Temurin notice and build record (source commits) in
`/licenses/java-runtime/`.

Corresponding source:

- Source archive `OpenJDK21U-jdk-sources_21.0.13.1_2.tar.gz`:
  https://github.com/adoptium/temurin21-binaries/releases/tag/jdk-21.0.13.1%2B2
- Repository: https://github.com/adoptium/jdk21u (commit `8799347eca78`)
- Build scripts: https://github.com/adoptium/temurin-build

## Python packages (`/app/.venv`)

Each license text is in the package's `*.dist-info` directory under
`/app/.venv/lib/python3.12/site-packages/`. Packages vendored by setuptools keep theirs under
`setuptools/_vendor/`.

| Component | Version | License | Source |
| --- | --- | --- | --- |
| annotated-types | 0.8.0 | MIT | https://pypi.org/project/annotated-types/0.8.0/ |
| anyio | 4.16.0 | MIT | https://pypi.org/project/anyio/4.16.0/ |
| certifi | 2026.11.20 | MPL-2.0 | https://pypi.org/project/certifi/2026.11.20/ |
| h11 | 0.16.0 | MIT | https://pypi.org/project/h11/0.16.0/ |
| httpcore | 1.0.9 | BSD-3-Clause | https://pypi.org/project/httpcore/1.0.9/ |
| httpx | 0.28.1 | BSD-3-Clause | https://pypi.org/project/httpx/0.28.1/ |
| idna | 3.20 | BSD-3-Clause | https://pypi.org/project/idna/3.20/ |
| numpy | 2.5.5 | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0; the wheel also bundles OpenBLAS, LAPACK and GCC runtime libraries, listed in its `LICENSE.txt` | https://pypi.org/project/numpy/2.5.5/ |
| prometheus-client | 0.26.0 | Apache-2.0 AND BSD-2-Clause | https://pypi.org/project/prometheus-client/0.26.0/ |
| pydantic | 2.14.4 | MIT | https://pypi.org/project/pydantic/2.14.4/ |
| pydantic-core | 2.50.5 | MIT | https://pypi.org/project/pydantic-core/2.50.5/ |
| PyYAML | 6.0.4 | MIT | https://pypi.org/project/PyYAML/6.0.4/ |
| rrcf | 0.4.4 | MIT | https://pypi.org/project/rrcf/0.4.4/ |
| setuptools | 80.10.2 | MIT | https://pypi.org/project/setuptools/80.10.2/ |
| typing-extensions | 4.16.0 | PSF-2.0 | https://pypi.org/project/typing-extensions/4.16.0/ |
| typing-inspection | 0.4.5 | MIT | https://pypi.org/project/typing-inspection/0.4.5/ |

## Base image (`python:3.12-slim`)

CPython (PSF-2.0, `/usr/local/lib/python3.12/LICENSE.txt`) on Debian. Each Debian package has its
copyright file at `/usr/share/doc/<package>/copyright`, the common license texts are in
`/usr/share/common-licenses/`, and the source packages are at https://sources.debian.org/.
