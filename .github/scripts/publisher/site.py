from __future__ import annotations

import html
from datetime import UTC
from pathlib import Path

from .config import (
    GPG_KEY,
    PROFILES,
    REPOSITORY_NAME,
    SITE,
    Config,
    PublishError,
    RepositoryProfile,
    profile_order,
    repository_profile,
)
from .io import load_mapping, write_text
from .releases import parse_github_timestamp


def repository_entry(
    config: Config,
    repository_id: str,
    repository_path: str,
    description: str,
    enabled: bool,
) -> str:
    value = int(enabled)
    return f"""[{config.repository}-github:{repository_id}]
name={config.github_repository} (GitHub) - {description}
baseurl=https://{config.repository_owner}.github.io/{config.repository}/{repository_path}/
type=rpm-md
skip_if_unavailable=True
gpgcheck=1
gpgkey={GPG_KEY}
repo_gpgcheck=0
enabled={value}
enabled_metadata={value}
metadata_expire=6h

"""


def repofile(config: Config) -> None:
    description = config.profile.display_name
    profile = config.profile.name
    repository = f"{profile}-$releasever"
    definitions = (
        (profile, repository, f"{description} Fedora $releasever", True),
        (
            f"{profile}-debuginfo",
            f"{repository}-debuginfo",
            f"{description} Fedora $releasever - debuginfo",
            False,
        ),
    )
    content = "".join(
        repository_entry(config, *definition) for definition in definitions
    )
    destination = (
        Path("repo")
        / config.logical_repository
        / f"{config.repository}-{config.profile.name}-{config.releasever}.repo"
    )
    write_text(destination, content)


def read_lines(path: Path) -> list[str]:
    if not path.is_file():
        return []
    try:
        return [line for line in path.read_text(encoding="utf-8").splitlines() if line]
    except OSError as error:
        raise PublishError(f"Unable to read {path}: {error}") from error


def site_enable_commands(
    config: Config,
    profile: RepositoryProfile,
    releasever: str,
) -> list[str]:
    commands: list[str] = []
    for dependency_name in profile.dependency_repositories:
        dependency_repository = f"{dependency_name}-{releasever}"
        commands.append(
            "sudo dnf config-manager addrepo --from-repofile="
            f"https://{config.repository_owner}.github.io/{config.repository}/"
            f"{dependency_repository}/{config.repository}-{dependency_name}-"
            f"{releasever}.repo"
        )
    repository_name = f"{profile.name}-{releasever}"
    commands.append(
        "sudo dnf config-manager addrepo --from-repofile="
        f"https://{config.repository_owner}.github.io/{config.repository}/"
        f"{repository_name}/{config.repository}-{profile.name}-{releasever}.repo"
    )
    return commands


def site_generation_time(repository: Path) -> str:
    marker = repository / "generation.json"
    if not marker.is_file():
        return "Unknown"
    try:
        generation = load_mapping(marker.read_text(encoding="utf-8"), str(marker))
    except OSError as error:
        raise PublishError(f"Unable to read {marker}: {error}") from error
    timestamp = parse_github_timestamp(
        generation.get("created_at"), f"repository generation {repository.name}"
    )
    return timestamp.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def site_card(
    config: Config,
    profile: RepositoryProfile,
    releasever: str,
    repository: str,
) -> str:
    directory = Path("repo") / repository
    packages = read_lines(directory / "packages.txt")
    options = PROFILES.get(profile.name, {})
    display_name = options.get("site_name", profile.display_name)
    description = options.get(
        "description", f"Packages from the {profile.source_branch} branch."
    )
    commands = "\n".join(site_enable_commands(config, profile, releasever))
    build_label = "build" if len(packages) == 1 else "builds"
    command_id = f"commands-{repository}"
    return f"""      <article class="card" id="{html.escape(repository)}">
        <div class="card-heading">
          <h2>{html.escape(display_name)} · Fedora {html.escape(releasever)}</h2>
          <button class="copy-button" type="button" data-copy-target="{html.escape(command_id)}" aria-label="Copy commands" title="Copy commands">
            <svg aria-hidden="true" viewBox="0 0 24 24"><path d="M8 7V5a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2h-2v2a3 3 0 0 1-3 3H5a3 3 0 0 1-3-3v-8a3 3 0 0 1 3-3h3Zm2 0h4a3 3 0 0 1 3 3v4h2V5h-9v2Zm4 2H5a1 1 0 0 0-1 1v8a1 1 0 0 0 1 1h9a1 1 0 0 0 1-1v-8a1 1 0 0 0-1-1Z"/></svg>
          </button>
        </div>
        <p class="description">{html.escape(description)}</p>
        <div class="facts">
          <span>{len(packages)} source package {build_label}</span>
          <span>Updated {html.escape(site_generation_time(directory))}</span>
        </div>
        <pre><code id="{html.escape(command_id)}">{html.escape(commands)}</code></pre>
      </article>"""


def site(config: Config) -> None:
    cards: list[tuple[tuple[int, str], int, str]] = []
    for directory in Path("repo").iterdir():
        match = REPOSITORY_NAME.fullmatch(directory.name)
        if (
            match is None
            or (PROFILES and match[1] not in PROFILES)
            or not (directory / "packages.txt").is_file()
            or not (directory / "repodata/repomd.xml").is_file()
        ):
            continue
        profile_name, releasever = match.groups()
        profile = repository_profile(profile_name)
        cards.append(
            (
                profile_order(profile.name),
                -int(releasever),
                site_card(config, profile, releasever, directory.name),
            )
        )
    rendered_cards = "\n".join(card for *_, card in sorted(cards))
    if not rendered_cards:
        rendered_cards = "      <p>No repositories have been published yet.</p>"
    source_url = f"https://github.com/{config.github_repository}"
    snapshot_link = ""
    if (Path("repo") / "snapshots/index.html").is_file():
        snapshot_link = (
            '      <p class="snapshot-link"><a href="snapshots/">'
            "Browse dated repository snapshots</a>.</p>"
        )
    title = html.escape(SITE.get("title", "RPM repositories"))
    heading = html.escape(SITE.get("heading", f"{config.repository} RPM repositories"))
    notice = html.escape(SITE.get("notice", ""))
    if notice:
        notice = (
            f'<aside class="notice"><strong>Use with care.</strong> {notice}</aside>'
        )
    content = f"""<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <meta name="description" content="{title} for Fedora">
    <title>{html.escape(config.repository)} · {title}</title>
    <link rel="stylesheet" href="style.css">
    <script src="site.js" defer></script>
  </head>
  <body>
    <header class="shell">
      <p class="eyebrow">Fedora RPM repositories</p>
      <h1>{heading}</h1>
      <p class="lede">Browse the available package streams and copy the commands
        for the repository you want to enable. Packages are built automatically
        and served from GitHub Releases.</p>
    </header>
    <main class="shell">
{notice}
{snapshot_link}
      <section class="grid" aria-label="Available repositories">
{rendered_cards}
      </section>
    </main>
    <footer class="shell">Published from
      <a href="{html.escape(source_url)}">{html.escape(config.github_repository)}</a>.
    </footer>
  </body>
</html>
"""
    write_text(Path("repo/index.html"), content)
    for asset in ("style.css", "site.js"):
        source = Path(".github/site") / asset
        try:
            content = source.read_text(encoding="utf-8")
        except OSError as error:
            raise PublishError(
                f"Unable to read site asset {source}: {error}"
            ) from error
        write_text(Path("repo") / asset, content)
