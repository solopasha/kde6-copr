ARG VERSION=45

FROM ghcr.io/oras-project/oras:v1.3.6 AS oras

ARG VERSION
RUN mkdir /out && \
    oras pull ghcr.io/solopasha/kde6-copr/kf6:latest-unstable-${VERSION} -o /out


FROM registry.fedoraproject.org/fedora:$VERSION

COPY --from=oras /out /tmp/rpms

COPY <<'EOF' /etc/yum.repos.d/_copr:copr.fedorainfracloud.org:solopasha:playground.repo
[copr:copr.fedorainfracloud.org:solopasha:playground]
name=Copr repo for playground owned by solopasha
baseurl=https://download.copr.fedorainfracloud.org/results/solopasha/playground/fedora-$releasever-$basearch/
type=rpm-md
skip_if_unavailable=False
gpgcheck=1
gpgkey=https://download.copr.fedorainfracloud.org/results/solopasha/playground/pubkey.gpg
repo_gpgcheck=0
enabled=0
enabled_metadata=0
includepkgs=gh
EOF

RUN rm /usr/share/dnf5/repos.d/fedora-cisco-openh264.repo && \
    dnf -y in /tmp/rpms/kf6-resultdir/kf6-srpm-macros*.rpm && \
    dnf -y up && dnf -y in --nodocs --setopt=install_weak_deps=False \
    --enablerepo=copr:copr.fedorainfracloud.org:solopasha:playground \
    'dnf5-command(repoclosure)' \
    binutils \
    bsdtar \
    # copr-cli \
    createrepo_c \
    curl \
    distribution-gpg-keys \
    fd-find \
    file \
    gh \
    git-core \
    gnupg2 \
    jq \
    libabigail \
    luajit \
    parallel \
    perl-interpreter \
    python3-pyelftools \
    rpm-sign \
    rpmdevtools \
    tar \
    yq \
    zstd && \
    dnf -y upgrade --enablerepo=updates-testing --refresh --advisory=FEDORA-2026-8c0b575c3c && \
    dnf clean all && \
    useradd -M -u 1001 builduser

USER builduser
