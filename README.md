# Game-IV Forum archive

The generator reads the Game-IV SQL dump and backup ZIP and writes a static, read-only forum archive. It uses Python 3.10 or later and the standard library. Run these commands from the repository root.

## Generate and open

Build the News preview for board 15.

~~~powershell
python archive_forum.py build --sql "D:\Programming\Game-IV\killerri_gameiv.sql" --zip "D:\Programming\Game-IV\game-iv-backup.zip" --output .archive-preview --board 15 --replace
~~~

Open [.archive-preview/index.html](.archive-preview/index.html) directly in a browser. For all confirmed guest boards, omit the board selector and use the full archive directory.

~~~powershell
python archive_forum.py build --sql "D:\Programming\Game-IV\killerri_gameiv.sql" --zip "D:\Programming\Game-IV\game-iv-backup.zip" --output .archive --replace
~~~

Open [.archive/index.html](.archive/index.html) directly, or start the optional loopback server.

~~~powershell
python archive_forum.py serve --output .archive --port 8000
~~~

The server supports [the archive home](http://127.0.0.1:8000/) and original SMF routes such as [index.php?topic=151](http://127.0.0.1:8000/index.php?topic=151). It redirects legacy post routes with a message ID in the query, such as `?topic=151.msg123`. Links inside generated HTML point directly to the target page and post anchor. The server picks up rebuilt archive files automatically. Stop a foreground server with Ctrl+C.

## Export rules

- SMF guest group `-1` must be allowed on the board, the board must use a known permission profile, the global guest setting must be enabled, and maintenance mode must be off. The exporter includes approved topics and posts with matching board and topic IDs. It uses the board permission profile to check guest attachment access.
- The SQL dump supplies post content and attachment names and relationships. Asset bytes come from the matched ZIP entries. The generator prints its counts, skipped board IDs, unavailable references, and any size differences or attachment errors.
- The archive uses the Game-IV guest theme’s original logo, category bar, and quote artwork. It renders Primary smileys from the backup using the forum’s saved mappings and each post’s smiley setting.
- Author bars use the backed-up avatars associated with exported authors. External avatars are omitted so browsing never loads them from the network.
- Topic pagination expands hidden ranges five pages at a time. Use **Go To** to enter a page directly.
- **Search** works on loopback or from a local file. It searches topic titles, reply subjects, displayed names, and authored post text, and can limit results to one board. Results link to the original archived posts.
- The archive restores matched public Dropbox images from the WebP copies in `recovered-media/`. It preserves inline images and ordinary links according to the original post markup. The build copies only images referenced by the selected boards.
- The Frontier the Void 2.0 GM Talk thread is an archive addition credited to killerrin. It includes the GM map and generated sector in PBP Discussion and appears in search.
- The optional `--gm-excerpts` input adds reviewed GM correspondence to a review build. Use a separate output directory for such builds.
- Posts retain their original IDs and display timestamps in UTC. Recognized BBCode formats text and quotes. An unavailable quote source gets a placeholder in place of the excerpt. Unclosed quote tags can also produce a placeholder. External media are ordinary links. Some legacy formatting and SMF actions have no static equivalent.
- The generator reads a fixed set of SQL columns and redacts email and IP literals it recognizes in exported text. Both generated directories are Git-ignored. `--replace` rebuilds a recognized archive directory and rejects directories with files outside its manifest.

Run the focused regression checks with `python -m unittest -v`.
