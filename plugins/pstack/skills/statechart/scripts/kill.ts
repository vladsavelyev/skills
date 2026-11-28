import { spawn } from "node:child_process";

const TASKKILL_NOT_FOUND = 128;

export const killGroup = (pid: number) =>
  new Promise<void>((resolve, reject) => {
    if (process.platform === "win32") {
      spawn("taskkill", ["/pid", String(pid), "/t", "/f"], { stdio: "ignore" })
        .on("error", reject)
        .on("exit", (code, signal) =>
          code === 0 || code === TASKKILL_NOT_FOUND
            ? resolve()
            : reject(new Error(`taskkill /pid ${pid} /t /f exited ${code ?? signal}`)),
        );
      return;
    }
    try {
      process.kill(-pid, "SIGKILL");
    } catch (error) {
      if (!(error instanceof Error && "code" in error && error.code === "ESRCH"))
        return reject(error);
    }
    resolve();
  });
