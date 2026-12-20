# Storage and crash recovery

Use a private 0700 directory on a local filesystem that supports user extended attributes, advisory locks, atomic rename, crash-atomic xattr updates and durable file and directory sync. `Directory::lock` traverses every path component with `O_PATH | O_DIRECTORY | O_NOFOLLOW | O_NOCTTY | O_CLOEXEC` (and `O_RDONLY` on the leaf), and all directory file operations (`newfstatat`, `openat` with `O_NOFOLLOW | O_NONBLOCK | O_NOCTTY | O_CLOEXEC`, `unlinkat`, `renameat2`) are anchored to `dirfd` with proved `EINTR` and short-transfer retry loops (`MAX_EINTR = 64`). Keep ancestors free of symlinks and reserve enough space for two generations per process. The maximum logical journal length is 1 GiB. A voter adds a 60-byte header. Known network/distributed filesystem types (`NFS`, `CIFS`, `FUSE`, `SMB2`, `9P`, `AFS`, `OCFS2`, `GPFS`, `LUSTRE`, `CODA`, `NCPFS`) are refused. The type check alone cannot establish persistence. A memory-backed mount is useful only for testing.

## Creating a standalone journal

The first `--init` or `--init-only` writes a 16-byte signature to a locked
private `ratdis.wal.init` file. Ratdis sets its frontier to 16, syncs the
file, publishes it as `ratdis.wal` with [RENAME_NOREPLACE](https://man7.org/linux/man-pages/man2/rename.2.html)
and syncs the directory. The filesystem must support that flag. It
prevents an initial publication from overwriting a target even if the
target appears just before the rename. The
[creation contract](../src/frontier.rt) binds all five calls to the
supplied descriptor and signature, both fixed filenames and the exclusive
rename flag. File selection and the filesystem's persistence guarantees
remain external assumptions. The [directory lock](https://man7.org/linux/man-pages/man2/flock.2.html)
coordinates cooperating processes. Keep all ancestors stable and prevent
other writers from bypassing this lock.

After a failed first creation, inspect the volume before retrying. A failed
final directory sync can leave a complete journal visible. Check that
journal and reopen without `--init`. If creation stopped before publication,
an explicit retry in the original new directory can discard a private,
unlocked stage of at most 16 bytes matching a prefix of the expected
signature. It refuses an existing active WAL or replacement stage.
Ordinary restarts never create a missing journal or promote a staged file.
A directory with another role's active or temporary files is also refused,
including a voter retirement marker. Preserve the original role and files
until recovery is complete.
[Fault tests](../tests/test_initialization.py) cover short writes, ENOSPC,
concurrent initializers, stale files and interrupted recovery.

## Selecting the recovery prefix

[The restart reader](../src/startup.rt) requests the committed boundary for the recorded file size. It reads the 16-byte signature with `pread64` at offset zero for a standalone owner or 60 for a voter. It then replays through that exact boundary. The private `Origin` value carries the end and reconstructed time floor together. A non-initializing `Journal::open` must return the corresponding end and floor. The size from file metadata bounds the boundary and detects an uncommitted tail.

[The IO specification](../specs/Startup.antt) ties a successful reopen to those reads. The replay argument assumes stable positional reads on an exclusively held descriptor. If media damage prevents a read, the process may refuse startup. A voter also checks that the boundary includes its installed snapshot.

## Commit order

The standalone log and each voter's accepted log have a mandatory inode attribute named `user.ratdis.frontier`. Its 16 bytes contain `RDEND001`, a little-endian u32 **exclusive** journal end including the 16-byte signature, and a little-endian CRC32C of the first 12 bytes. The voter's 60-byte header is outside this offset. Read barriers leave it unchanged. Metadata follows the inode when a fresh snapshot replaces an old generation.

For a nonempty batch, Ratdis performs the following in order.

1. Append the entire batch to the same locked file. A short write fails the batch.
2. Wait for `fdatasync` to succeed.
3. Replace the committed length attribute in one call.
4. Wait for `fsync` before allowing a vote or dependent client reply.

The [journal decision](../specs/Commit.antt) uses the **actual pending bytes** on entry to `Journal::commit`. With a local log, the empty case may send immediately. A nonempty batch requires the four successful calls on the journal descriptor above. With replication enabled, even an empty batch requires a [round of voter confirmations](quorum-proof.md). A failed or short mirror write ends the attempt before that round. In either mode the commit trace records the exact sequence of client send attempts and kernel results. The caller is responsible for choosing the client descriptors and reply buffers. Opening the right file and retaining its descriptor across compaction are also separate obligations.

The [IO contract](../specs/Release.antt) of [publish](../src/frontier.rt) checks this trace on the descriptor and bytes supplied to it. A successful return requires all four successful calls. The append contract also binds that trace to the encoded end and the exact replies. The read contract checks the attribute bytes received from the kernel against the file length. This is a proof of program actions. It assumes the filesystem, controller and drive actually honor the barriers. A power loss before step 3 leaves the old boundary. Once step 3 starts, recovery may see either boundary until step 4 finishes. All bytes referenced by either one have already passed the data barrier. A client losing its connection without receiving a reply must treat that operation as uncertain.

See [Linux extended attributes](https://man7.org/linux/man-pages/man7/xattr.7.html) for atomic access and [fsync](https://man7.org/linux/man-pages/man2/fsync.2.html) for the separate directory requirement. Validate power-loss behavior on the actual storage stack before use.

## Restart and operator actions

* `--check` validates offline without changing files. It refuses any extra tail, missing metadata, failure marker, short committed prefix, invalid record or identity mismatch.
* A normal restart refuses missing or corrupt committed data. It ignores arbitrary bytes **after** a valid committed end within the file cap, including a complete-looking record. Below the compaction threshold, or with compaction disabled, Ratdis copies the validated prefix to a fresh private inode with two 64 KiB buffers. It compares each page against a positional read from the destination, sets its boundary, syncs, renames and syncs the directory before serving. Voter restart and explicit recovery always retain the committed offsets.
* If an ordinary standalone restart is already due to compact, it writes just one fresh generation. It filters the validated table at a sample no earlier than the journal clock, keeps the order of live cells in each bucket and preserves absolute deadlines. It stamps the new end and [reads back](../src/review.rt) the staged signature, length, optional clock and every retained cell in order. The checker reuses the journal decoder and compares records in a 64 KiB window against the filtered table. Only an empty table of bucket headers is needed alongside that table for validation. Compaction can renumber cells and shorten the log. The threshold rearms at the larger of the configured interval and the new length plus half that interval.
* An empty `ratdis.failed` file is a best-effort operator interlock. A full or damaged device may refuse even this file. Absence of the marker does not certify healthy media. A fresh descriptor can miss an earlier writeback error, as described by [Rebello et al.](https://www.usenix.org/conference/atc20/presentation/rebello). Startup never promotes unmarked bytes by syncing the old file.
* When the interlock is present, disable restarts. Preserve the data, diagnose the device and confirm the filesystem is healthy. For a standalone journal run `ratdis --dir DIR --recover` offline, then `ratdis --dir DIR --check`. For a voter supply its original voter identity and port to both commands. Recovery only clears the interlock after successfully replacing the validated generation. A missing or invalid committed prefix requires recovery from an authoritative source. Never reinitialize an existing member as a shortcut.
* A backup must preserve the extended attribute with the same inode contents and include the original voter promise where applicable. Stop the process for an offline copy. An older image of a voter must never rejoin an active group. CRC32C detects accidental corruption with limited coverage. It cannot establish freshness or protect against hostile storage.

On startup a short read, short write or unequal readback aborts renewal. The replacement receives the entire copied prefix or compact image before its attribute update. The [installation procedure](../src/storage.rt) syncs the new file, renames relative to the locked directory and syncs that directory. If the final sync fails the service must exit, even though the new name may already be visible. On restart only a validated generation can be installed. A readback can come from the page cache and does not replace either sync.

Development logs from before this format lack the boundary. An automatic conversion would guess which bytes were committed. Refill a new cache from the authoritative store, or export keys through the old server after validating that data independently. Missing metadata always fails closed.

### When a storage fault requires intervention

The following failure paths stop the process. Check the device before
restarting. A storage failure never authorizes a dependent reply.

| Failed operation | State at restart |
|---|---|
| [Standalone commit](../src/journal.rt) or [voter APPEND](../src/voter.rt) | The process attempts to create and sync the marker. The committed frontier determines which records survived. |
| Voter PREPARE or PROMOTE publication after opening the stage | The voter attempts to create and sync the marker. A failed final directory sync can leave a new promise or position visible without a reply. |
| First creation, startup renewal, compaction or ordinary voter INSTALL | These use a separate inode. The process adds no marker on this path. Before rename, the old name remains authoritative. After rename, revalidate whichever complete generation is visible. A stale stage never supplants it. |
| Opening a stage, or writing a quorum owner's disposable mirror | No marker is added. Check the working directory and permissions. A quorum owner must elect again from voters. |

A marker blocks an owner or standby before it can request new promises,
even in an otherwise empty working directory. Apply recovery to the
original standalone journal or voter. A working directory for a quorum
owner contains no authoritative journal. Use a separate healthy private
directory for that role.

[Creation faults](../tests/test_initialization.py) exercise both sides of
the rename. [Voter faults](../tests/test_voter.py) check automatic restart
after an interrupted INSTALL, and [promotion faults](../tests/test_promotion.py)
check the interlock and offline recovery.

## Testing below the filesystem

The [unprivileged virtual disk experiment](../tests/disk/) boots a new Linux kernel for each recovery. It fails a selected block write or a cache flush below ext4 and checks the wire response, server exit and recovered bytes. It also tests power cuts on each distinct persistent image during a successful write. Keep testing the actual deployment storage separately. Its writeback cache and power failure semantics can differ.
