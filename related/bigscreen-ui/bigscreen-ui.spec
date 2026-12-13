%global commit0 b3a1ed29107aa1faf075a3cf3e8d3ecd738a58a1
%global shortcommit0 %{sub %{commit0} 1 7}
%global bumpver 1

Name:           bigscreen-ui
Version:        0.1.0%{?bumpver:^%{bumpver}.git%{shortcommit0}}
Release:        1%{?dist}
Summary:        Qt UI components targeted towards big screen utilisation

License:        CC-BY-SA-4.0 AND LGPL-2.0-or-later AND LGPL-2.1-only AND LGPL-3.0-only
URL:            https://invent.kde.org/libraries/bigscreen-ui
%kde_meta
BuildSystem:    cmake_kf6

BuildRequires:  cmake(Qt6Core)
BuildRequires:  cmake(Qt6Qml)
BuildRequires:  cmake(Qt6Quick)
BuildRequires:  cmake(Qt6QuickControls2)

BuildRequires:  cmake(KF6ColorScheme)
BuildRequires:  cmake(KF6CoreAddons)
BuildRequires:  cmake(KF6I18n)
BuildRequires:  cmake(KF6Kirigami)

%description
Bigscreen UI provides reusable Qt Quick components designed for applications
targeting TV/console style platforms (i.e. Plasma Bigscreen).

%files -f %{name}.lang
%license LICENSES/*
%doc README.md
%{_kf6_qmldir}/org/kde/bigscreen/

%changelog
%{?kde_snapshot_changelog_entry}
* Tue Nov 03 2026 Steve Cossette <farchord@gmail.com> - 0.1.0
- Initial Release
