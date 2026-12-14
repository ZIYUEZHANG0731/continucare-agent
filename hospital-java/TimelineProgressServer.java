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
import java.util.Properties;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.ThreadPoolExecutor;
import java.util.concurrent.TimeUnit;
import java.util.regex.Pattern;

public final class TimelineProgressServer {
    private static final String PATH = "/timeline-progress";
    private static final Pattern HASH = Pattern.compile("[0-9a-f]{64}");
    private static final int MAX_BODY_BYTES = 194;
    private static final int HTTP_WORKERS = 4;
    private static final int DB_SESSIONS = HTTP_WORKERS + 1; // The dispatcher can run one request on saturation.
    private static final long IDLE_CHECK_NANOS = TimeUnit.SECONDS.toNanos(1);

    private final String jdbcUrl;
    private final Properties jdbcOptions = new Properties();
    private final ArrayBlockingQueue<DatabaseSession> sessions = new ArrayBlockingQueue<>(DB_SESSIONS);

    private TimelineProgressServer(int postgresPort, String database, String user) {
        if (!database.matches("[a-z_][a-z0-9_]{0,62}") || !user.matches("[a-z_][a-z0-9_]{0,62}")) {
            throw new IllegalArgumentException("Use simple PostgreSQL database and role names");
        }
        jdbcUrl = "jdbc:postgresql://127.0.0.1:" + postgresPort + "/" + database;
        jdbcOptions.setProperty("user", user);
        jdbcOptions.setProperty("sslmode", "disable");
        jdbcOptions.setProperty("connectTimeout", "1");
        jdbcOptions.setProperty("socketTimeout", "2");
        jdbcOptions.setProperty("options", "-c statement_timeout=1000");
        for (int i = 0; i < DB_SESSIONS; i++) {
            sessions.add(new DatabaseSession());
        }
    }

    public static void main(String[] args) throws IOException, SQLException {
        if (args.length != 4) {
            throw new IllegalArgumentException("Usage: TimelineProgressServer HTTP_PORT POSTGRES_PORT DATABASE USER");
        }
        int port = Integer.parseInt(args[0]);
        TimelineProgressServer progress = new TimelineProgressServer(Integer.parseInt(args[1]), args[2], args[3]);
        try (Connection db = progress.connect(); PreparedStatement sql = db.prepareStatement(
                "CREATE TABLE IF NOT EXISTS timeline_progress ("
                        + "scope TEXT PRIMARY KEY CHECK (scope ~ '^[0-9a-f]{64}$'), "
                        + "snapshot TEXT NOT NULL CHECK (snapshot ~ '^[0-9a-f]{64}$'))")) {
            sql.execute();
        }
        HttpServer server = HttpServer.create(new InetSocketAddress("127.0.0.1", port), 16);
        server.createContext(PATH, progress::handle);
        server.setExecutor(new ThreadPoolExecutor(HTTP_WORKERS, HTTP_WORKERS, 0, TimeUnit.SECONDS,
                new ArrayBlockingQueue<>(16), new ThreadPoolExecutor.CallerRunsPolicy()));
        server.start();
        System.out.println("Timeline progress listening on http://127.0.0.1:" + server.getAddress().getPort() + PATH);
    }

    private Connection connect() throws SQLException {
        return DriverManager.getConnection(jdbcUrl, jdbcOptions);
    }

    private final class DatabaseSession {
        private Connection connection;
        private long lastUsed;

        private Connection open() throws SQLException {
            if (connection != null && System.nanoTime() - lastUsed >= IDLE_CHECK_NANOS && !connection.isValid(1)) {
                discard();
            }
            if (connection == null) {
                connection = connect();
            }
            return connection;
        }

        private void discard() {
            if (connection != null) {
                try {
                    connection.close();
                } catch (SQLException ignored) {
                    // The connection can no longer be handed off to another request.
                } finally {
                    connection = null;
                }
            }
        }
    }

    private void handle(HttpExchange exchange) throws IOException {
        try {
            if (!exchange.getRequestURI().toString().equals(PATH)) {
                send(exchange, 404, "");
                return;
            }
            if (!exchange.getRequestMethod().equals("POST")) {
                exchange.getResponseHeaders().set("Allow", "POST");
                send(exchange, 405, "");
                return;
            }
            if (!"application/octet-stream".equals(exchange.getRequestHeaders().getFirst("Content-Type"))) {
                send(exchange, 415, "");
                return;
            }
            byte[] body = exchange.getRequestBody().readNBytes(MAX_BODY_BYTES + 1);
            String[] values = new String(body, StandardCharsets.US_ASCII).split("\n", -1);
            if (body.length > MAX_BODY_BYTES || !valid(values)) {
                send(exchange, 400, "");
                return;
            }
            DatabaseSession session = sessions.poll();
            if (session == null) {
                send(exchange, 503, "");
                return;
            }
            int status;
            String snapshot = "";
            boolean reusable = false;
            try {
                Connection db = session.open();
                if (values.length == 1) {
                    status = 200;
                    snapshot = current(db, values[0], false);
                } else {
                    db.setAutoCommit(false);
                    boolean saved = save(db, values[0], values[1], values[2]);
                    db.commit();
                    db.setAutoCommit(true);
                    status = saved ? 204 : 409;
                }
                reusable = true;
            } catch (SQLException failure) {
                status = 503;
            } finally {
                if (!reusable) {
                    session.discard();
                }
                session.lastUsed = System.nanoTime();
                sessions.add(session);
            }
            send(exchange, status, snapshot);
        } finally {
            exchange.close();
        }
    }

    private static boolean valid(String[] values) {
        if (values.length != 1 && values.length != 3) {
            return false;
        }
        return HASH.matcher(values[0]).matches() && (values.length == 1
                || ((values[1].isEmpty() || HASH.matcher(values[1]).matches()) && HASH.matcher(values[2]).matches()));
    }

    private static String current(Connection db, String scope, boolean lock) throws SQLException {
        String query = "SELECT snapshot FROM timeline_progress WHERE scope = ?";
        try (PreparedStatement sql = db.prepareStatement(lock ? query + " FOR UPDATE" : query)) {
            sql.setString(1, scope);
            try (ResultSet rows = sql.executeQuery()) {
                return rows.next() ? rows.getString(1) : "";
            }
        }
    }

    private static boolean save(Connection db, String scope, String previous, String snapshot) throws SQLException {
        if (previous.isEmpty()) {
            try (PreparedStatement sql = db.prepareStatement(
                    "INSERT INTO timeline_progress (scope, snapshot) VALUES (?, ?) ON CONFLICT (scope) DO NOTHING")) {
                sql.setString(1, scope);
                sql.setString(2, snapshot);
                if (sql.executeUpdate() == 1) {
                    return true;
                }
            }
        }
        String current = current(db, scope, true);
        if (current.equals(snapshot)) {
            return true;
        }
        if (!current.equals(previous)) {
            return false;
        }
        try (PreparedStatement sql = db.prepareStatement("UPDATE timeline_progress SET snapshot = ? WHERE scope = ?")) {
            sql.setString(1, snapshot);
            sql.setString(2, scope);
            return sql.executeUpdate() == 1;
        }
    }

    private static void send(HttpExchange exchange, int status, String body) throws IOException {
        byte[] bytes = body.getBytes(StandardCharsets.US_ASCII);
        exchange.getResponseHeaders().set("Cache-Control", "no-store");
        exchange.getResponseHeaders().set("Connection", "close");
        exchange.getResponseHeaders().set("Content-Type", "application/octet-stream");
        exchange.sendResponseHeaders(status, bytes.length == 0 ? -1 : bytes.length);
        if (bytes.length != 0) {
            exchange.getResponseBody().write(bytes);
        }
    }
}
