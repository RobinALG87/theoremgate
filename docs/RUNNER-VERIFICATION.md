# Runner verification

The reviewed profile contains only fixed argument vectors. The runner executes them with `shell=False` in an explicit checkout and checks the exact submitted revision and clean Git status before and after each run. `THEOREMGATE_TOKEN` is used only by the verifier's HTTP client. The runner removes it from its own live environment before any check starts and never passes it to a child; on Linux it also marks itself non-dumpable (`PR_SET_DUMPABLE=0`), so a same-user check cannot read `/proc/<runner>/environ` or `mem` or ptrace the runner. Child stdout is suppressed and only bounded status/JUnit counts are submitted.

The task's `required_checks` IDs must match the profile exactly and in order. A `command` check is allowed only for an ID outside the task's `test_checks` list (which defaults to `required_checks`); it cannot satisfy a test control. Pytest receives a temporary JUnit path outside the repository. `dotnet` checks receive `--logger trx;LogFileName=results.trx` and `--results-directory` as separate argv values and are parsed from TRX counters. Missing reports, zero executed tests, failures/errors, any skipped or not-executed test, non-zero exit, timeout, stale HEAD, or dirty checkout is failed closed. Passing test evidence includes explicit zero counts for failures, errors and skipped; command checks leave test counts null.

The local runner is not a sandbox. Use a CI container or dedicated machine for untrusted repository code. The verifier identity/token must be separate from worker credentials; the worker cannot choose commands or submit evidence.

**Credential boundary.** Check commands execute repository code that a worker controls. Any process running as the same OS user as the runner can, in principle, read the runner's memory or any file the runner can read. Hiding the token from the child environment is therefore hygiene, not isolation. On Linux the non-dumpable runner closes the `/proc` and ptrace paths for an unprivileged same-user check (root or `CAP_SYS_PTRACE` still bypasses it). On Windows there is no equivalent per-process protection: a same-user check can open the runner process and read its memory. For untrusted code, run checks as a different, unprivileged OS user or in a separate container from the process that holds the verifier token, and never give the check user read access to the token file.

## Process-tree containment

Child stdout and stderr are discarded; nothing the child prints is buffered by the runner. Each check's process tree is contained when the check ends, whether it timed out or the direct child exited while descendants kept running:

- **Windows:** the child is created suspended, assigned to a new Job Object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, and only then resumed, so no descendant starts outside the job. The job is terminated after the check and the runner waits up to five seconds for it to report no active process; otherwise the check fails closed with `process containment failed`. If the runner itself dies, the closed job handle kills the tree. Verified locally on Windows 11 / CPython 3.12.10.
- **POSIX:** the child starts in a new session and process group, and the whole group receives `SIGKILL` when the check ends. Where `os.waitid` exists (Linux) the direct child stays unreaped until the group is signalled, so its group id cannot be reused in between, and the runner waits up to five seconds for the process group to drain. **Verified on Linux x86_64 (CPython 3.12.13, .NET 8.0.428) inside a Linux container.**

While the group still answers `killpg` the runner re-sends `SIGKILL` on every poll; it treats the group as drained only after a complete `/proc` scan shows nothing but zombies of that group. Unreadable `/proc` entries, `hidepid` mounts and foreign PID namespaces count as "possibly alive" and fail closed with `process containment failed` at the deadline.

Limits: this is containment, not a sandbox. On POSIX a descendant that calls `setsid()`/`setpgid()` leaves the group, and descendants survive if the runner is killed with `SIGKILL`. On Windows a check can ask an out-of-job broker to start a process for it (WMI `Win32_Process.Create`, Task Scheduler, COM/ShellExecute via the shell, services); such a process is not in the job and survives the check. Use a CI container, cgroup or dedicated machine as the isolation boundary for untrusted repository code, for example:

```sh
docker run --rm --init --network=none --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,size=64m \
  --pids-limit=64 --memory=512m --cpus=1 \
  --cap-drop=ALL --security-opt=no-new-privileges:true \
  theoremgate:0.5.0b2 <reviewed-command>
```
