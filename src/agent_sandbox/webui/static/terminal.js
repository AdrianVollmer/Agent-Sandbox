// The shell drawer's terminal, loaded on demand so the page stays light.
import { FitAddon } from "./vendor/addon-fit.mjs";
import { Terminal } from "./vendor/xterm.mjs";

const encoder = new TextEncoder();

function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

/**
 * Attach a terminal to `container` and connect it to the shell at `url`.
 * Returns an object with close(). onExit gets a message to show once the shell is gone.
 */
export function openTerminal(container, { url, onOpen, onExit }) {
  if (!document.querySelector('link[href$="xterm.css"]')) {
    document.head.append(Object.assign(document.createElement("link"), { rel: "stylesheet", href: "/static/vendor/xterm.css" }));
  }
  const term = new Terminal({
    cursorBlink: true,
    fontFamily: cssVar("--mono"),
    fontSize: 14,
    theme: {
      background: cssVar("--terminal-bg"),
      foreground: cssVar("--terminal-fg"),
      cursor: cssVar("--amber"),
    },
  });
  const fit = new FitAddon();
  term.loadAddon(fit);
  container.replaceChildren();
  term.open(container);
  fit.fit();

  const scheme = location.protocol === "https:" ? "wss" : "ws";
  const socket = new WebSocket(`${scheme}://${location.host}${url}&rows=${term.rows}&cols=${term.cols}`);
  socket.binaryType = "arraybuffer";
  let ended = false;

  const end = (message) => {
    if (ended) return;
    ended = true;
    observer.disconnect();
    term.options.disableStdin = true;
    term.write(`\r\n\x1b[2m${message}\x1b[0m\r\n`);
    onExit(message);
  };

  socket.addEventListener("open", () => {
    onOpen();
    term.focus();
  });
  socket.addEventListener("message", (event) => {
    if (typeof event.data !== "string") {
      term.write(new Uint8Array(event.data));
      return;
    }
    const message = JSON.parse(event.data);
    if (message.type === "exit") end(`Shell exited with code ${message.code}`);
    else if (message.type === "error") end(`Cannot open a shell: ${message.message}`);
  });
  socket.addEventListener("close", () => end("Connection closed"));

  term.onData((data) => {
    if (socket.readyState === WebSocket.OPEN) socket.send(encoder.encode(data));
  });
  term.onResize(({ rows, cols }) => {
    if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: "resize", rows, cols }));
  });
  const observer = new ResizeObserver(() => fit.fit());
  observer.observe(container);

  return {
    close() {
      ended = true;
      observer.disconnect();
      socket.close();
      term.dispose();
    },
  };
}
