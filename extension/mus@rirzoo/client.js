// Talks to `mus serve`: one JSON request out, JSON-line events back. Never blocks the shell.
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

const SOCK = GLib.build_filenamev([GLib.get_user_runtime_dir(), 'mus.sock']);
const client = new Gio.SocketClient();

// one JSON request out, JSON-line events back; never blocks the shell
export function send(req, onEvent, onEnd, onError) {
    const run = {cancellable: new Gio.Cancellable(), conn: null, finished: false};
    client.connect_async(Gio.UnixSocketAddress.new(SOCK), run.cancellable, (c, res) => {
        try {
            run.conn = c.connect_finish(res);
        } catch (e) {
            if (run.cancellable.is_cancelled())
                return;
            onError('down', e.message);
            return;
        }
        write(run, req);
        const input = Gio.DataInputStream.new(run.conn.get_input_stream());
        const next = () => input.read_line_async(GLib.PRIORITY_DEFAULT, run.cancellable, (s, r) => {
            let line;
            try {
                [line] = s.read_line_finish_utf8(r);
            } catch (e) {
                if (!run.cancellable.is_cancelled())
                    onError('lost', e.message);
                return;
            }
            if (line === null) {
                run.conn.close(null);
                onEnd();
                return;
            }
            try {
                const ev = JSON.parse(line);
                if (ev && typeof ev === 'object')
                    onEvent(ev);
            } catch (e) {
                logError(e, 'mus');
            }
            next();
        });
        next();
    });
    return run;
}

// let go of a request: nothing more arrives from it
export function drop(run) {
    run.cancellable.cancel();
    run.conn?.close_async(GLib.PRIORITY_DEFAULT, null, null);
}

export function write(run, obj) {
    const bytes = new GLib.Bytes(new TextEncoder().encode(`${JSON.stringify(obj)}\n`));
    run.conn.get_output_stream().write_bytes_async(bytes, GLib.PRIORITY_DEFAULT, run.cancellable, (s, r) => {
        try {
            s.write_bytes_finish(r);
        } catch (e) {
            if (!run.cancellable.is_cancelled())
                logError(e, 'mus write');
        }
    });
}
