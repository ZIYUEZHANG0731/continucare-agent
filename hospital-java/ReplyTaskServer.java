import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;

import java.io.IOException;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.PreparedStatement;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Statement;
import java.time.format.DateTimeFormatter;
import java.time.format.DateTimeFormatterBuilder;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.ThreadPoolExecutor;
import java.util.concurrent.TimeUnit;
import java.util.regex.Pattern;

/** Local, insert-only receipts for a patient's confirmation of a signed preparation task. */
public final class ReplyTaskServer {
    private static final String PATH = "/reply-task-completions";
    private static final Pattern DIGEST = Pattern.compile("[0-9a-f]{64}");
    private static final DateTimeFormatter INSTANT = new DateTimeFormatterBuilder().appendInstant(3).toFormatter();
    private final String url;
    private final String user;

    private ReplyTaskServer(int port, String database, String user) {
        if (port < 1 || port > 65535 || !database.matches("[a-z_][a-z0-9_]{0,62}")
                || !user.matches("[a-z_][a-z0-9_]{0,62}")) throw new IllegalArgumentException();
        this.user = user;
        url = "jdbc:postgresql://127.0.0.1:" + port + "/" + database
                + "?sslmode=disable&connectTimeout=1&socketTimeout=2&options=-c%20statement_timeout=800";
    }

    public static void main(String[] args) throws IOException, SQLException {
        if (args.length != 4) {
            throw new IllegalArgumentException("Usage: ReplyTaskServer HTTP_PORT POSTGRES_PORT DATABASE USER");
        }
        ReplyTaskServer tasks = new ReplyTaskServer(Integer.parseInt(args[1]), args[2], args[3]);
        try (Connection db = tasks.connect(); Statement sql = db.createStatement()) {
            db.setAutoCommit(false);
            sql.execute("SELECT pg_advisory_xact_lock(hashtext('continucare.reply_task_completions'))");
            sql.execute("CREATE TABLE IF NOT EXISTS reply_task_ledger ("
                    + "singleton boolean PRIMARY KEY CHECK (singleton), id uuid NOT NULL DEFAULT gen_random_uuid())");
            sql.execute("INSERT INTO reply_task_ledger(singleton) VALUES (true) ON CONFLICT DO NOTHING");
            sql.execute("CREATE TABLE IF NOT EXISTS reply_task_completions ("
                    + "scope text NOT NULL CHECK (scope ~ '^[0-9a-f]{64}$'), "
                    + "actor text NOT NULL CHECK (actor ~ '^[0-9a-f]{64}$'), "
                    + "task text NOT NULL CHECK (task ~ '^[0-9a-f]{64}$'), "
                    + "completed_at timestamptz(3) NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY (scope,task))");
            db.commit();
        }
        HttpServer server = HttpServer.create(new InetSocketAddress("127.0.0.1", Integer.parseInt(args[0])), 16);
        server.createContext(PATH, tasks::handle);
        server.setExecutor(new ThreadPoolExecutor(4, 4, 0, TimeUnit.SECONDS,
                new ArrayBlockingQueue<>(16), new ThreadPoolExecutor.CallerRunsPolicy()));
        server.start();
        System.out.println("http://127.0.0.1:" + server.getAddress().getPort() + PATH);
    }

    private Connection connect() throws SQLException {
        return DriverManager.getConnection(url, user, null);
    }

    private void handle(HttpExchange exchange) throws IOException {
        try {
            if (!exchange.getRequestURI().toString().equals(PATH)) {
                send(exchange, 404, "");
            } else if (!exchange.getRequestMethod().equals("POST")) {
                exchange.getResponseHeaders().set("Allow", "POST");
                send(exchange, 405, "");
            } else if (!"application/octet-stream".equals(exchange.getRequestHeaders().getFirst("Content-Type"))) {
                send(exchange, 415, "");
            } else {
                byte[] body = exchange.getRequestBody().readNBytes(257);
                String[] fields = new String(body, StandardCharsets.US_ASCII).split("\n", -1);
                if (body.length > 256 || !valid(fields)) {
                    send(exchange, 400, "");
                    return;
                }
                String result;
                try (Connection db = connect()) {
                    db.setAutoCommit(false);
                    result = execute(db, fields);
                    db.commit();
                } catch (SQLException failure) {
                    send(exchange, 503, "");
                    return;
                }
                send(exchange, 200, result);
            }
        } finally {
            exchange.close();
        }
    }

    private static boolean valid(String[] fields) {
        if (fields.length == 1) return fields[0].equals("identity");
        if (fields.length != 3 && fields.length != 4) return false;
        if (!fields[0].matches("[0-9a-f]{32}")) return false;
        for (int i = 1; i < fields.length; i++) if (!DIGEST.matcher(fields[i]).matches()) return false;
        return true;
    }

    private static String execute(Connection db, String[] fields) throws SQLException {
        try (Statement sql = db.createStatement();
             ResultSet row = sql.executeQuery("SELECT id FROM reply_task_ledger WHERE singleton")) {
            if (!row.next()) throw new SQLException();
            String ledger = row.getString(1).replace("-", "");
            if (fields.length == 1) return ledger;
            if (!ledger.equals(fields[0])) throw new SQLException();
        }
        boolean write = fields.length == 4;
        if (write) {
            try (PreparedStatement insert = db.prepareStatement(
                    "INSERT INTO reply_task_completions(scope,actor,task) VALUES (?,?,?) ON CONFLICT DO NOTHING")) {
                for (int i = 1; i <= 3; i++) insert.setString(i, fields[i]);
                insert.executeUpdate();
            }
        }
        // A separate statement sees the winning transaction after a concurrent INSERT waited on its key.
        StringBuilder result = new StringBuilder();
        int count = 0;
        try (PreparedStatement read = db.prepareStatement(
                "SELECT task,completed_at FROM reply_task_completions WHERE scope=? AND actor=?"
                        + (write ? " AND task=?" : ""))) {
            for (int i = 1; i < fields.length; i++) read.setString(i, fields[i]);
            try (ResultSet rows = read.executeQuery()) {
                while (rows.next()) {
                    result.append('\n').append(rows.getString(1)).append(' ')
                            .append(INSTANT.format(rows.getTimestamp(2).toInstant()));
                    count++;
                }
            }
        }
        if (write && count != 1) throw new SQLException();
        return Integer.toString(count) + result;
    }

    private static void send(HttpExchange exchange, int status, String payload) throws IOException {
        byte[] bytes = payload.getBytes(StandardCharsets.US_ASCII);
        exchange.getResponseHeaders().set("Content-Type", "application/octet-stream");
        exchange.getResponseHeaders().set("Cache-Control", "no-store");
        exchange.getResponseHeaders().set("Connection", "close");
        exchange.sendResponseHeaders(status, bytes.length == 0 ? -1 : bytes.length);
        if (bytes.length != 0) exchange.getResponseBody().write(bytes);
    }
}
