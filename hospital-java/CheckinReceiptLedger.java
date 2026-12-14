import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.PreparedStatement;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Statement;

/** Local, insert-only shadow of terminal check-in request states. */
public final class CheckinReceiptLedger {
    private static final int BATCH = 128;
    private static final String FIELDS =
            "request_key text PRIMARY KEY CHECK (request_key ~ '^[0-9a-f]{64}$'), "
            + "state text NOT NULL CHECK (state IN ('recorded','closed')), "
            + "proof text NOT NULL CHECK (proof ~ '^[0-9a-f]{64}$')";
    private static final String TABLE = "checkin_receipts_v1";

    public static void main(String[] args) {
        try {
            run(args);
        } catch (IOException | SQLException | IllegalArgumentException failure) {
            System.err.println("Receipt reconciliation incomplete.");
            System.exit(2);
        }
    }

    private static void run(String[] args) throws IOException, SQLException {
        if (args.length != 5 || !args[1].matches("[a-z_][a-z0-9_]{0,62}")
                || !args[2].matches("[a-z_][a-z0-9_]{0,62}") || !args[3].matches("copy|check")) {
            throw new IllegalArgumentException();
        }
        int port = Integer.parseInt(args[0]);
        long expected = Long.parseLong(args[4]);
        boolean copy = args[3].equals("copy");
        if (port < 1 || port > 65535 || expected < 0) throw new IllegalArgumentException();
        String url = "jdbc:postgresql://127.0.0.1:" + port + "/" + args[1] + "?connectTimeout=3&socketTimeout=20";
        try (Connection db = DriverManager.getConnection(url, args[2], null);
             Statement sql = db.createStatement()) {
            db.setAutoCommit(false);
            sql.execute("SET lock_timeout = '5s'");
            sql.execute("CREATE TEMP TABLE incoming (n bigint UNIQUE, " + FIELDS + ")");
            stage(db, expected);
            // Concurrent CREATE TABLE IF NOT EXISTS can race on PostgreSQL's catalog indexes.
            sql.execute("SELECT pg_advisory_xact_lock(hashtext('continucare." + TABLE + "'))");
            // A dry run against an empty database must not create any permanent object.
            if (copy) {
                sql.execute("CREATE TABLE IF NOT EXISTS " + TABLE + " (" + FIELDS + ")");
            } else {
                try (ResultSet row = sql.executeQuery("SELECT to_regclass('" + TABLE + "') IS NULL")) {
                    row.next();
                    if (row.getBoolean(1)) {
                        try (Statement temp = db.createStatement()) {
                            temp.execute("CREATE TEMP TABLE " + TABLE + " (" + FIELDS + ")");
                        }
                    }
                }
            }
            db.commit();
            Audit audit = compare(sql);
            long inserted = 0;
            if (copy && audit.missing > 0 && audit.conflicts == 0 && audit.unexpected == 0) {
                inserted = fill(db, expected);
                audit = compare(sql);
            }
            System.out.println(audit.report(inserted));
        }
    }

    private static void stage(Connection db, long expected) throws IOException, SQLException {
        BufferedReader input = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.US_ASCII));
        try (PreparedStatement add = db.prepareStatement("INSERT INTO incoming VALUES (?,?,?,?)")) {
            for (long n = 0; n < expected; n++) {
                String line = input.readLine();
                if (line == null) throw new IOException();
                String[] fields = line.split(" ", -1);
                if (fields.length != 3) throw new IOException();
                add.setLong(1, n);
                for (int i = 0; i < fields.length; i++) add.setString(i + 2, fields[i]);
                add.addBatch();
                if ((n + 1) % BATCH == 0) add.executeBatch();
            }
            if (input.readLine() != null) throw new IOException();
            add.executeBatch();
        }
    }

    private static long fill(Connection db, long expected) throws SQLException {
        long inserted = 0;
        try (PreparedStatement insert = db.prepareStatement(
                "INSERT INTO " + TABLE + " (request_key,state,proof)"
                + " SELECT i.request_key,i.state,i.proof FROM incoming i"
                + " LEFT JOIN " + TABLE + " t USING(request_key)"
                + " WHERE i.n>=? AND i.n<? AND t.request_key IS NULL"
                + " ORDER BY i.request_key ON CONFLICT (request_key) DO NOTHING")) {
            for (long start = 0; start < expected; start += BATCH) {
                insert.setLong(1, start);
                insert.setLong(2, start + BATCH);
                inserted += insert.executeUpdate();
                db.commit();
            }
        }
        return inserted;
    }

    private static Audit compare(Statement sql) throws SQLException {
        try (ResultSet row = sql.executeQuery(
                "SELECT count(*) FILTER (WHERE i.state='recorded'), count(*) FILTER (WHERE i.state='closed'),"
                + " count(*) FILTER (WHERE t.request_key IS NULL), count(*) FILTER (WHERE i.request_key IS NULL),"
                + " count(*) FILTER (WHERE i.state<>t.state OR i.proof<>t.proof)"
                + " FROM incoming i FULL JOIN " + TABLE + " t USING(request_key)")) {
            row.next();
            return new Audit(row);
        }
    }

    private static final class Audit {
        final long recorded, closed, missing, unexpected, conflicts;

        Audit(ResultSet row) throws SQLException {
            recorded = row.getLong(1);
            closed = row.getLong(2);
            missing = row.getLong(3);
            unexpected = row.getLong(4);
            conflicts = row.getLong(5);
        }

        String report(long inserted) {
            return "{\"recorded\":" + recorded + ",\"closed\":" + closed
                    + ",\"matching\":" + (recorded + closed - missing - conflicts)
                    + ",\"missing\":" + missing + ",\"unexpected\":" + unexpected
                    + ",\"conflicts\":" + conflicts + ",\"inserted\":" + inserted + "}";
        }
    }
}
