# Network Manager for iPhone & iPad

**A native file manager for your NAS, network shares, cloud storage and Synology Download Station.**

Network Manager is an independent iOS/iPadOS application from the developer of Home Media Catalog. It connects directly to your storage services; a Home Media Catalog server is not required. It is currently in development and has not yet been published on the App Store.

[Features](#features) · [Support](#support) · [Privacy policy](#privacy-policy) · [Terms of use](#terms-of-use) · [Third-party notices](#third-party-notices)

## Features

| Area | Capabilities |
| --- | --- |
| Network storage | Synology File Station over HTTPS, SMB, NFS, FTP and SFTP; multiple saved connections |
| Cloud and local storage | Read-only OneDrive integration with Microsoft sign-in; user-selected iCloud Drive and local folders through iOS Files |
| File browser | Native iPhone navigation and adaptive iPad split views; expandable directory tree, list/grid/details, sorting, search and thumbnails |
| File management | Rename, create folders, copy, move, delete, multi-selection and drag-and-drop where supported by the selected provider; server-side ZIP compression on compatible Synology NAS devices |
| Media and documents | Quick Look previews, local copies, sharing, and supported media streaming to compatible external players |
| Download Station | Monitor Synology downloads and seeding, progress and transfer rates; pause/resume, cancel and remove tasks; add URLs, magnet links, torrent and NZB descriptors; filter and select torrent links copied from Safari; reveal completed downloads in the file browser when the destination is known |

The app targets iOS and iPadOS 18 or later. Available operations depend on the protocol, server version, configured permissions and device capabilities. QuickConnect relay support is experimental. Network Manager does not host files, provide torrent content or operate a download service of its own.

## Support

The public [issue tracker](https://github.com/albaintor/home-media-catalog/issues) is shared with Home Media Catalog. Please prefix new reports with **[Network Manager]** and provide your app version, iOS/iPadOS version, relevant connection type, expected behavior and steps to reproduce.

- [Search existing reports](https://github.com/albaintor/home-media-catalog/issues?q=is%3Aissue+%22Network+Manager%22)
- [Open a Network Manager support issue](https://github.com/albaintor/home-media-catalog/issues/new?title=%5BNetwork%20Manager%5D%20)
- [Return to the public project](https://github.com/albaintor/home-media-catalog)

GitHub issues are public. Do not include passwords, authentication codes, access tokens, private tracker links, personal file names, private addresses or unredacted logs.

## Privacy policy

**Last updated: December 2, 2026.**

This policy describes the current development version of Network Manager. It applies to the app, not the independent Home Media Catalog service, your own servers or third-party services.

### Data processed on your device

Network Manager processes the connection names and addresses, account identifiers, credentials, folder paths, preferences, file metadata, download task information, and content necessary to perform actions you request. Connection configuration and preferences are stored locally. Saved passwords, supported authentication tokens and trusted Synology device identifiers are stored in the iOS Keychain. One-time verification codes are not intentionally retained. Files selected for preview or local copying and cached thumbnails may be stored locally.

When you explicitly use the paste/import action, the app reads the relevant clipboard representations or chosen files to identify URLs and download descriptors. Clipboard parsing takes place on the device. Only the items you choose to submit are sent to the configured download service. Private URLs may contain authentication information: do not share them publicly.

### Network connections and third parties

The app communicates directly with the servers and services you configure. Those services receive the authentication data, file paths, content or download requests needed to fulfill your actions. The operator of each server determines its own logging, access controls and retention. In particular:

- Synology File Station and Download Station receive requests on your NAS. QuickConnect discovery, if used, communicates with Synology infrastructure and may use a relay.
- OneDrive uses Microsoft authentication and Microsoft Graph to access authorized files. Microsoft handles the account sign-in.
- iCloud Drive and local Files access use Apple's document picker and selected-folder permissions.
- External players and share destinations receive the content or access URL you explicitly choose to share. Their own privacy practices apply.
- When a URL, magnet link or descriptor is submitted to Download Station, the NAS may contact the specified host, tracker and peers. Those parties may receive the NAS's network address and information necessary for the transfer.

Network Manager has no required developer-operated account, cloud backend, advertising SDK or intentional developer analytics collection in the current implementation. Opening support links uses GitHub, which has its own privacy policy. Apple may separately process App Store or platform diagnostics according to your settings.

Use trusted servers and networks. DSM connections use HTTPS without bypassing certificate validation. FTP is unencrypted; other protocols also depend on their configuration. A trusted VPN or appropriate encrypted connection is recommended for remote access.

### Retention, deletion and your choices

Remove a saved connection in Settings to remove its saved credentials from the app. Manage local copies and caches on the device and revoke cloud authorizations through the provider as appropriate. Uninstalling the app removes its ordinary app container, but Keychain items and externally stored data may persist depending on iOS and provider behavior. Removing a connection or uninstalling the app does not delete remote files or cancel NAS tasks automatically.

The app does not provide a developer-hosted personal-data account. For privacy questions or requests concerning information actually supplied to the developer, contact the maintainer through the [support repository](https://github.com/albaintor/home-media-catalog) without posting sensitive data publicly. Third-party services handle their own data rights requests.

Provider policies: [Apple](https://www.apple.com/legal/privacy/), [Microsoft](https://privacy.microsoft.com/privacystatement), [Synology](https://www.synology.com/company/legal/privacy), [GitHub](https://docs.github.com/en/site-policy/privacy-policies/github-general-privacy-statement).

## Terms of use

Network Manager is a client for storage and download services that you control or are authorized to access. Use it only with appropriate permission and in compliance with applicable law, copyright and the terms of your service providers. The app does not supply or license the content you access. You are responsible for the downloads you request, any redistribution or seeding, and the permissions of your accounts.

File operations can modify or remove data on remote systems. Keep independent backups, check destinations and confirm destructive actions carefully. Removing active download tasks may remove incomplete data depending on the NAS's behavior. The availability and accuracy of task status and file destinations depend on the remote service.

The app is provided on an as-available basis. The developer does not guarantee uninterrupted operation, compatibility with all servers or file formats, or the recovery of lost data. Nothing in these terms limits mandatory consumer rights or excludes liability where applicable law does not allow such exclusion.

If distributed through the App Store without a separate approved end-user license agreement, Apple's [standard licensed application EULA](https://www.apple.com/legal/internet-services/itunes/dev/stdeula/) applies to the application license. These usage notes do not replace applicable mandatory terms.

Network Manager is not affiliated with or endorsed by Synology, Microsoft, Apple, or the developers of external players. Product names and trademarks belong to their respective owners.

## Third-party notices

Network Manager uses Apple platform frameworks and third-party software. The following project links identify principal direct dependencies and media components:

| Project | Source / license information |
| --- | --- |
| AMSMB2 | [Repository](https://github.com/amosavian/AMSMB2) |
| Citadel | [Repository](https://github.com/orlandos-nl/Citadel) |
| NFSKit | [Repository](https://github.com/alexiscn/NFSKit) |
| SwiftNIO | [Repository](https://github.com/apple/swift-nio) |
| SwiftNIO SSH fork | [Repository](https://github.com/Wellz26/swift-nio-ssh) |
| ZIPFoundation | [Repository](https://github.com/weichsel/ZIPFoundation) |
| PrismCore / FFmpeg Apple adapter | [Adapter source](https://github.com/albaintor/ffmpeg-apple/tree/prismcore-dynamic) |
| FFmpeg | [Source and licensing information](https://ffmpeg.org/legal.html) |
| MPVKit | [Repository](https://github.com/Wenzlik/MPVKit) |

The respective copyright notices and licenses govern those components. The final distribution's bundled license texts, transitive dependency inventory and FFmpeg/libmpv build configuration must be checked before release; this preliminary list is not a complete redistribution notice or a certification of license compliance.

© 2026 Network Manager project / albaintor. All third-party rights are reserved by their respective owners.
