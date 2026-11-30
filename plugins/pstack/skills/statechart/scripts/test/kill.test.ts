import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { mock, test } from "node:test";
import { fileURLToPath } from "node:url";
import { killGroup } from "../kill.ts";

const here = path.dirname(fileURLToPath(import.meta.url));

const gone = (pid: number) => {
  try {
    process.kill(-pid, 0);
    return false;
  } catch (error) {
    return (error as NodeJS.ErrnoException).code === "ESRCH";
  }
};

test("killGroup stops a running group, and a group that is already gone is no error", async () => {
  const child = spawn(process.execPath, ["-e", "setTimeout(() => {}, 60_000)"], {
    detached: true,
    stdio: "ignore",
  });
  const exited = once(child, "exit");
  await killGroup(Number(child.pid));
  await exited;
  assert.ok(gone(Number(child.pid)));
  await killGroup(Number(child.pid));
});

test("killGroup rejects an error other than a group that is gone", async () => {
  const denied = Object.assign(new Error("kill EPERM"), { code: "EPERM" });
  const kill = mock.method(process, "kill", () => {
    throw denied;
  });
  try {
    await assert.rejects(killGroup(4321), denied);
    assert.deepEqual(kill.mock.calls[0].arguments, [-4321, "SIGKILL"]);
  } finally {
    kill.mock.restore();
  }
});

const onWindows = async (taskkill: string | undefined, check: () => Promise<void>) => {
  const bin = fs.mkdtempSync(path.join(os.tmpdir(), "statechart-taskkill-"));
  if (taskkill !== undefined)
    fs.writeFileSync(path.join(bin, "taskkill"), `#!/bin/sh\n${taskkill}\n`, { mode: 0o755 });
  const platform = Object.getOwnPropertyDescriptor(process, "platform");
  const saved = process.env.PATH;
  Object.defineProperty(process, "platform", { value: "win32" });
  process.env.PATH = bin;
  try {
    await check();
  } finally {
    if (platform) Object.defineProperty(process, "platform", platform);
    process.env.PATH = saved;
  }
};

test("on Windows, killGroup takes taskkill's success and its process-not-found exit", () =>
  onWindows('[ "$*" = "/pid 4321 /t /f" ] || exit 9; exit ${EXIT}', async () => {
    for (const code of ["0", "128"]) {
      process.env.EXIT = code;
      await killGroup(4321);
    }
    delete process.env.EXIT;
  }));

test("on Windows, killGroup rejects any other taskkill exit, and a taskkill that cannot start", async () => {
  await onWindows("exit 1", () =>
    assert.rejects(killGroup(4321), { message: "taskkill /pid 4321 /t /f exited 1" }),
  );
  await onWindows(undefined, () => assert.rejects(killGroup(4321), { code: "ENOENT" }));
});

test("the janitor cleans up when its stdin breaks, then fails with the error", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "statechart-janitor-"));
  const worker = spawn(process.execPath, ["-e", "setTimeout(() => {}, 60_000)"], {
    detached: true,
    stdio: "ignore",
  });
  const workerExited = once(worker, "exit");
  const server = net.createServer((peer) => setTimeout(() => peer.resetAndDestroy(), 300));
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const socket = net.connect((server.address() as net.AddressInfo).port, "127.0.0.1");
  await once(socket, "connect");
  const janitor = spawn(
    process.execPath,
    [path.join(here, "../janitor.ts"), String(worker.pid), dir],
    { stdio: [socket, "ignore", "pipe"] },
  );
  let stderr = "";
  janitor.stderr.on("data", (chunk: Buffer) => (stderr += chunk));
  const [status] = await once(janitor, "close");
  socket.destroy();
  server.close();
  assert.match(stderr, /ECONNRESET/);
  assert.notEqual(status, 0);
  assert.equal(fs.existsSync(dir), false);
  await workerExited;
  assert.ok(gone(Number(worker.pid)));
});
