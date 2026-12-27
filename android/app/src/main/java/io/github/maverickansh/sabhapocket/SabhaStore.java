package io.github.maverickansh.sabhapocket;

import android.content.ContentResolver;
import android.content.Context;
import android.net.Uri;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedInputStream;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Locale;
import java.util.regex.Pattern;
import java.util.zip.ZipEntry;
import java.util.zip.ZipInputStream;

/**
 * Local offline storage manager for imported `.sabha` bundles (Papers + Code Codex).
 * Unpacks each `.sabha` ZIP cleanly under `filesDir/bundles/<uid>/` while keeping
 * per-bundle reading state (`local_state.json`) across updates.
 */
public final class SabhaStore {
    private static final Pattern SAFE_UID = Pattern.compile("^[A-Za-z0-9._-]{1,96}$");
    private static final Pattern SAFE_ASSET = Pattern.compile("^[A-Za-z0-9._-]{1,128}$");
    private static final long MAX_UNPACK_BYTES = 512L * 1024L * 1024L;

    private final File bundlesRoot;
    private final File pageCacheRoot;

    public SabhaStore(Context context) {
        this.bundlesRoot = new File(context.getFilesDir(), "bundles");
        this.pageCacheRoot = new File(context.getCacheDir(), "pages");
        if (!bundlesRoot.exists()) bundlesRoot.mkdirs();
        if (!pageCacheRoot.exists()) pageCacheRoot.mkdirs();
    }

    public File getPageCacheDir(String uid) {
        validateUid(uid);
        File dir = new File(pageCacheRoot, uid);
        if (!dir.exists()) dir.mkdirs();
        return dir;
    }

    public synchronized JSONObject importFromUri(Context context, Uri uri) throws Exception {
        ContentResolver cr = context.getContentResolver();
        File tmpDir = new File(bundlesRoot, "_tmp_" + System.currentTimeMillis());
        if (!tmpDir.mkdirs()) {
            throw new IOException("Could not create temporary unpack directory");
        }
        long totalBytes = 0;
        try (InputStream rawIn = cr.openInputStream(uri)) {
            if (rawIn == null) throw new IOException("Could not open selected file");
            String tmpCanonical = tmpDir.getCanonicalPath() + File.separator;
            try (ZipInputStream zis = new ZipInputStream(new BufferedInputStream(rawIn, 32768))) {
                ZipEntry entry;
                byte[] buf = new byte[16384];
                while ((entry = zis.getNextEntry()) != null) {
                    if (entry.isDirectory()) {
                        zis.closeEntry();
                        continue;
                    }
                    String name = entry.getName().replace('\\', '/');
                    while (name.startsWith("/")) name = name.substring(1);
                    if (name.isEmpty() || name.contains("..")) {
                        zis.closeEntry();
                        continue;
                    }
                    File outFile = new File(tmpDir, name);
                    if (!outFile.getCanonicalPath().startsWith(tmpCanonical)) {
                        throw new SecurityException("Blocked unsafe path in .sabha archive: " + name);
                    }
                    File parent = outFile.getParentFile();
                    if (parent != null && !parent.exists()) parent.mkdirs();
                    try (FileOutputStream fos = new FileOutputStream(outFile)) {
                        int n;
                        while ((n = zis.read(buf)) > 0) {
                            totalBytes += n;
                            if (totalBytes > MAX_UNPACK_BYTES) {
                                throw new IOException("Bundle exceeds maximum unpacked size (512 MB)");
                            }
                            fos.write(buf, 0, n);
                        }
                    }
                    zis.closeEntry();
                }
            }

            File manifestFile = new File(tmpDir, "manifest.json");
            if (!manifestFile.isFile()) {
                throw new IllegalArgumentException("Not a valid .sabha file (missing manifest.json)");
            }
            JSONObject manifest = new JSONObject(readUtf8(manifestFile));
            if (!"sabha".equals(manifest.optString("format"))) {
                throw new IllegalArgumentException("Not a valid .sabha bundle (unexpected format)");
            }
            String kind = manifest.optString("kind");
            if (!"study".equals(kind) && !"codex".equals(kind)) {
                throw new IllegalArgumentException("Unsupported .sabha kind: " + kind);
            }
            if ("study".equals(kind) && !new File(tmpDir, "paper.json").isFile()) {
                throw new IllegalArgumentException("Paper bundle missing paper.json");
            }
            if ("codex".equals(kind) && !new File(tmpDir, "artifact.json").isFile()) {
                throw new IllegalArgumentException("Codex bundle missing artifact.json");
            }

            String rawId = manifest.optString("id", "").trim();
            String safeId = rawId.replaceAll("[^A-Za-z0-9._-]+", "_");
            if (safeId.isEmpty()) safeId = String.valueOf(System.currentTimeMillis());
            if (safeId.length() > 72) safeId = safeId.substring(0, 72);
            String uid = kind + "_" + safeId;

            manifest.put("uid", uid);
            manifest.put("imported_ts", System.currentTimeMillis() / 1000.0);
            manifest.put("size_bytes", totalBytes);
            writeUtf8(manifestFile, manifest.toString());

            File targetDir = new File(bundlesRoot, uid);
            // Preserve local reading state (last page, seen, marks, notes) if re-importing an updated bundle
            byte[] prevState = null;
            File oldStateFile = new File(targetDir, "local_state.json");
            if (oldStateFile.isFile()) {
                prevState = readBytes(oldStateFile);
            }
            if (targetDir.exists()) {
                deleteRecursive(targetDir);
            }
            // Clear stale rendered PDF page cache on re-import
            File oldPageCache = new File(pageCacheRoot, uid);
            if (oldPageCache.exists()) {
                deleteRecursive(oldPageCache);
            }
            if (!tmpDir.renameTo(targetDir)) {
                copyRecursive(tmpDir, targetDir);
                deleteRecursive(tmpDir);
            }
            if (prevState != null) {
                try (FileOutputStream fos = new FileOutputStream(new File(targetDir, "local_state.json"))) {
                    fos.write(prevState);
                }
            }
            if ("codex".equals(kind)) {
                try { splitCodexIfLarge(targetDir); } catch (Exception ignored) {}
            }
            return manifest;
        } catch (Exception e) {
            deleteRecursive(tmpDir);
            throw e;
        }
    }

    public synchronized JSONArray listBundles() {
        List<JSONObject> rows = new ArrayList<>();
        File[] dirs = bundlesRoot.listFiles();
        if (dirs != null) {
            for (File d : dirs) {
                if (!d.isDirectory() || d.getName().startsWith("_tmp_")) continue;
                File mf = new File(d, "manifest.json");
                if (!mf.isFile()) continue;
                try {
                    JSONObject m = new JSONObject(readUtf8(mf));
                    m.put("uid", d.getName());
                    File sf = new File(d, "local_state.json");
                    if (sf.isFile()) {
                        try {
                            m.put("state", new JSONObject(readUtf8(sf)));
                        } catch (Exception ignored) {
                        }
                    }
                    rows.add(m);
                } catch (Exception ignored) {
                }
            }
        }
        Collections.sort(rows, (a, b) -> Double.compare(
                b.optDouble("imported_ts", 0),
                a.optDouble("imported_ts", 0)));
        JSONArray arr = new JSONArray();
        for (JSONObject r : rows) arr.put(r);
        return arr;
    }

    public synchronized String readBundlePayloadJson(String uid) throws IOException {
        validateUid(uid);
        File dir = new File(bundlesRoot, uid);
        File mf = new File(dir, "manifest.json");
        if (!mf.isFile()) throw new IOException("Bundle not found: " + uid);

        String manifestStr = readUtf8(mf);
        String kind = "";
        try {
            kind = new JSONObject(manifestStr).optString("kind", "");
        } catch (Exception ignored) {
        }
        String stateStr = "{}";
        File sf = new File(dir, "local_state.json");
        if (sf.isFile()) {
            String raw = readUtf8(sf).trim();
            if (raw.startsWith("{")) stateStr = raw;
        }

        // Stream-assemble JSON directly so large artifacts don't double-allocate in org.json DOM!
        StringBuilder sb = new StringBuilder(16384);
        sb.append("{\"uid\":").append(JSONObject.quote(uid));
        sb.append(",\"manifest\":").append(manifestStr);
        sb.append(",\"state\":").append(stateStr);
        if ("study".equals(kind)) {
            sb.append(",\"study\":").append(readJsonOrDefault(new File(dir, "study.json"), "{}"));
            sb.append(",\"paper\":").append(readJsonOrDefault(new File(dir, "paper.json"), "{}"));
            sb.append(",\"explains\":").append(readJsonOrDefault(new File(dir, "explains.json"), "{}"));
            sb.append(",\"regions\":").append(readJsonOrDefault(new File(dir, "regions.json"), "[]"));
        } else {
            File metaFile = new File(dir, "codex_meta.json");
            File artFile = new File(dir, "artifact.json");
            if (!metaFile.isFile() && artFile.isFile() && artFile.length() > 512 * 1024) {
                try { splitCodexIfLarge(dir); } catch (Exception ignored) {}
            }
            sb.append(",\"artifact\":").append(readJsonOrDefault(metaFile.isFile() ? metaFile : artFile, "{}"));
        }
        sb.append('}');
        return sb.toString();
    }

    public synchronized String readCellJson(String uid, int cellIndex) throws IOException {
        validateUid(uid);
        File f = new File(new File(new File(bundlesRoot, uid), "cells"), cellIndex + ".json");
        if (!f.isFile()) return "{\"error\":\"cell not found\"}";
        return readUtf8(f);
    }

    /**
     * Split mega-repo `artifact.json` (>512 KB) once on import into `codex_meta.json` + per-cell
     * `cells/<index>.json` files so opening even an 83k-LOC repo takes <80 ms on phone!
     */
    private void splitCodexIfLarge(File bundleDir) throws Exception {
        File artFile = new File(bundleDir, "artifact.json");
        if (!artFile.isFile() || artFile.length() <= 512 * 1024) return;
        JSONObject art = new JSONObject(readUtf8(artFile));
        JSONObject doc = art.optJSONObject("doc");
        if (doc == null) doc = art.optJSONObject("document");
        if (doc == null) return;
        JSONArray cells = doc.optJSONArray("cells");
        if (cells == null || cells.length() <= 8) return;

        File cellsDir = new File(bundleDir, "cells");
        if (!cellsDir.exists()) cellsDir.mkdirs();

        JSONArray stubs = new JSONArray();
        for (int i = 0; i < cells.length(); i++) {
            JSONObject c = cells.optJSONObject(i);
            if (c == null) continue;
            int idx = c.optInt("index", i);
            writeUtf8(new File(cellsDir, idx + ".json"), c.toString());

            JSONObject stub = new JSONObject();
            stub.put("index", idx);
            if (c.has("path")) stub.put("path", c.optString("path"));
            if (c.has("file_path")) stub.put("file_path", c.optString("file_path"));
            if (c.has("label")) stub.put("label", c.optString("label"));
            if (c.has("language")) stub.put("language", c.optString("language"));
            if (c.has("cell_type")) stub.put("cell_type", c.optString("cell_type"));
            if (c.has("execution_count")) stub.put("execution_count", c.opt("execution_count"));
            if (c.has("start_line")) stub.put("start_line", c.optInt("start_line", 1));
            if (c.has("end_line")) stub.put("end_line", c.optInt("end_line", 1));
            stub.put("lines", new JSONArray());
            stub.put("_lazy", true);
            stubs.put(stub);
        }
        doc.put("cells", stubs);
        art.put("_split", true);
        writeUtf8(new File(bundleDir, "codex_meta.json"), art.toString());
    }

    public synchronized void saveState(String uid, String stateJson) throws IOException {
        validateUid(uid);
        File dir = new File(bundlesRoot, uid);
        if (!dir.isDirectory()) throw new IOException("Bundle not found");
        File target = new File(dir, "local_state.json");
        File tmp = new File(dir, "local_state.json.tmp");
        writeUtf8(tmp, stateJson);
        if (!tmp.renameTo(target)) {
            writeUtf8(target, stateJson);
            tmp.delete();
        }
    }

    public synchronized boolean deleteBundle(String uid) {
        validateUid(uid);
        File dir = new File(bundlesRoot, uid);
        File cache = new File(pageCacheRoot, uid);
        if (cache.exists()) deleteRecursive(cache);
        return !dir.exists() || deleteRecursive(dir);
    }

    public File getPdfFile(String uid) {
        validateUid(uid);
        File f = new File(new File(bundlesRoot, uid), "source.pdf");
        return f.isFile() ? f : null;
    }

    public File getAssetFile(String uid, String name) {
        validateUid(uid);
        if (name == null || !SAFE_ASSET.matcher(name).matches()) return null;
        File f = new File(new File(new File(bundlesRoot, uid), "assets"), name);
        return f.isFile() ? f : null;
    }

    private static void validateUid(String uid) {
        if (uid == null || !SAFE_UID.matcher(uid).matches()) {
            throw new IllegalArgumentException("Invalid bundle uid");
        }
    }

    private static String readJsonOrDefault(File f, String fallback) {
        if (!f.isFile()) return fallback;
        try {
            String s = readUtf8(f).trim();
            return s.isEmpty() ? fallback : s;
        } catch (IOException e) {
            return fallback;
        }
    }

    private static String readUtf8(File f) throws IOException {
        return new String(readBytes(f), StandardCharsets.UTF_8);
    }

    private static byte[] readBytes(File f) throws IOException {
        ByteArrayOutputStream out = new ByteArrayOutputStream((int) Math.min(f.length(), 1024 * 1024));
        try (FileInputStream fis = new FileInputStream(f)) {
            byte[] buf = new byte[16384];
            int n;
            while ((n = fis.read(buf)) > 0) out.write(buf, 0, n);
        }
        return out.toByteArray();
    }

    private static void writeUtf8(File f, String text) throws IOException {
        try (FileOutputStream fos = new FileOutputStream(f)) {
            fos.write(text.getBytes(StandardCharsets.UTF_8));
        }
    }

    private static boolean deleteRecursive(File f) {
        if (f.isDirectory()) {
            File[] children = f.listFiles();
            if (children != null) {
                for (File c : children) deleteRecursive(c);
            }
        }
        return f.delete();
    }

    private static void copyRecursive(File src, File dst) throws IOException {
        if (src.isDirectory()) {
            if (!dst.exists()) dst.mkdirs();
            File[] children = src.listFiles();
            if (children != null) {
                for (File c : children) copyRecursive(c, new File(dst, c.getName()));
            }
        } else {
            try (FileInputStream in = new FileInputStream(src); FileOutputStream out = new FileOutputStream(dst)) {
                byte[] buf = new byte[16384];
                int n;
                while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
            }
        }
    }

    public static String mimeForName(String name) {
        String lower = name.toLowerCase(Locale.US);
        if (lower.endsWith(".html")) return "text/html";
        if (lower.endsWith(".js") || lower.endsWith(".mjs")) return "application/javascript";
        if (lower.endsWith(".css")) return "text/css";
        if (lower.endsWith(".json")) return "application/json";
        if (lower.endsWith(".svg")) return "image/svg+xml";
        if (lower.endsWith(".png")) return "image/png";
        if (lower.endsWith(".jpg") || lower.endsWith(".jpeg")) return "image/jpeg";
        if (lower.endsWith(".webp")) return "image/webp";
        if (lower.endsWith(".woff2")) return "font/woff2";
        return "application/octet-stream";
    }
}
