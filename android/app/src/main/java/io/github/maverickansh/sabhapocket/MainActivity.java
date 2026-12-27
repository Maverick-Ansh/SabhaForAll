package io.github.maverickansh.sabhapocket;

import android.annotation.SuppressLint;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Context;
import android.content.Intent;
import android.graphics.Color;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.view.View;
import android.view.ViewGroup;
import android.webkit.JavascriptInterface;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;
import android.widget.Toast;

import androidx.activity.OnBackPressedCallback;
import androidx.activity.result.ActivityResultLauncher;
import androidx.activity.result.contract.ActivityResultContracts;
import androidx.annotation.Nullable;
import androidx.appcompat.app.AppCompatActivity;
import androidx.core.view.WindowCompat;
import androidx.core.view.WindowInsetsCompat;
import androidx.core.view.WindowInsetsControllerCompat;

import org.json.JSONObject;

import java.io.ByteArrayInputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * Sabha Pocket — 100% offline Android reader for `.sabha` Paper + Lantern + Code Codex bundles.
 * Serves the embedded UI & offline bundle APIs locally on `https://sabha.local/...` via
 * WebViewClient.shouldInterceptRequest + native Android PdfRenderer + JavaScript bridge.
 */
public class MainActivity extends AppCompatActivity {
    private static final String VIRTUAL_HOST = "sabha.local";
    private static final String APP_START_URL = "https://" + VIRTUAL_HOST + "/app/index.html";

    private WebView webView;
    private SabhaStore store;
    private PdfPageRenderer pdfRenderer;
    private final ExecutorService ioPool = Executors.newSingleThreadExecutor();
    private volatile String pendingOpenUid = null;
    private volatile boolean webReady = false;

    private final ActivityResultLauncher<String[]> openDocLauncher =
            registerForActivityResult(new ActivityResultContracts.OpenDocument(), uri -> {
                if (uri != null) {
                    importUriAsync(uri);
                }
            });

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(@Nullable Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        store = new SabhaStore(this);
        pdfRenderer = new PdfPageRenderer();

        getWindow().setStatusBarColor(Color.parseColor("#0B0E14"));
        getWindow().setNavigationBarColor(Color.parseColor("#0B0E14"));

        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(Color.parseColor("#0B0E14"));

        webView = new WebView(this);
        webView.setBackgroundColor(Color.parseColor("#0B0E14"));
        webView.setOverScrollMode(View.OVER_SCROLL_NEVER);
        root.addView(webView, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        setContentView(root);

        WebSettings ws = webView.getSettings();
        ws.setJavaScriptEnabled(true);
        ws.setDomStorageEnabled(true);
        ws.setDatabaseEnabled(true);
        ws.setAllowFileAccess(false);
        ws.setAllowContentAccess(false);
        ws.setBuiltInZoomControls(false);
        ws.setDisplayZoomControls(false);
        ws.setUseWideViewPort(true);
        ws.setLoadWithOverviewMode(true);
        ws.setMediaPlaybackRequiresUserGesture(false);
        ws.setCacheMode(WebSettings.LOAD_DEFAULT);

        webView.addJavascriptInterface(new SabhaBridge(), "SabhaNative");
        webView.setWebChromeClient(new WebChromeClient());
        webView.setWebViewClient(new LocalWebViewClient());

        getOnBackPressedDispatcher().addCallback(this, new OnBackPressedCallback(true) {
            @Override
            public void handleOnBackPressed() {
                if (webView == null) {
                    finish();
                    return;
                }
                webView.evaluateJavascript(
                        "(function(){return window.__sabhaBack ? !!window.__sabhaBack() : false;})()",
                        val -> {
                            if (!"true".equals(val)) {
                                setEnabled(false);
                                getOnBackPressedDispatcher().onBackPressed();
                                setEnabled(true);
                            }
                        });
            }
        });

        handleIncomingIntent(getIntent());
        webView.loadUrl(APP_START_URL);
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handleIncomingIntent(intent);
    }

    @Override
    protected void onDestroy() {
        pdfRenderer.close();
        ioPool.shutdownNow();
        if (webView != null) {
            webView.destroy();
            webView = null;
        }
        super.onDestroy();
    }

    private void handleIncomingIntent(@Nullable Intent intent) {
        if (intent == null) return;
        String action = intent.getAction();
        Uri uri = null;
        if (Intent.ACTION_VIEW.equals(action)) {
            uri = intent.getData();
        } else if (Intent.ACTION_SEND.equals(action)) {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                uri = intent.getParcelableExtra(Intent.EXTRA_STREAM, Uri.class);
            } else {
                @SuppressWarnings("deprecation")
                Uri legacy = intent.getParcelableExtra(Intent.EXTRA_STREAM);
                uri = legacy;
            }
        }
        if (uri != null) {
            importUriAsync(uri);
        }
    }

    private void importUriAsync(Uri uri) {
        runOnUiThread(() -> emitJs("window.__sabhaImporting && window.__sabhaImporting(true)"));
        ioPool.execute(() -> {
            try {
                JSONObject manifest = store.importFromUri(getApplicationContext(), uri);
                String uid = manifest.getString("uid");
                String title = manifest.optString("title", "Bundle");
                pendingOpenUid = uid;
                runOnUiThread(() -> {
                    Toast.makeText(this, "Imported: " + title, Toast.LENGTH_SHORT).show();
                    if (webReady) {
                        emitJs("if(window.__sabhaImported){window.__sabhaImporting && window.__sabhaImporting(false);"
                                + "window.__sabhaImported(" + JSONObject.quote(uid) + ");}");
                    }
                });
            } catch (Exception e) {
                String msg = e.getMessage() != null ? e.getMessage() : "Could not import .sabha file";
                runOnUiThread(() -> {
                    Toast.makeText(this, "Import failed: " + msg, Toast.LENGTH_LONG).show();
                    emitJs("window.__sabhaImporting && window.__sabhaImporting(false);"
                            + "window.__sabhaImportError && window.__sabhaImportError(" + JSONObject.quote(msg) + ")");
                });
            }
        });
    }

    private void emitJs(String code) {
        if (webView != null) {
            webView.evaluateJavascript(code, null);
        }
    }

    private final class LocalWebViewClient extends WebViewClient {
        @Override
        public void onPageFinished(WebView view, String url) {
            super.onPageFinished(view, url);
            webReady = true;
        }

        @Override
        public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
            Uri u = request.getUrl();
            if (u != null && VIRTUAL_HOST.equals(u.getHost())) {
                return false;
            }
            // Open external paper/GitHub URLs cleanly in the system browser if user taps one
            if (u != null && ("http".equals(u.getScheme()) || "https".equals(u.getScheme()))) {
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, u));
                } catch (Exception ignored) {
                }
                return true;
            }
            return false;
        }

        @Nullable
        @Override
        public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
            Uri uri = request.getUrl();
            if (uri == null || !VIRTUAL_HOST.equals(uri.getHost())) {
                return super.shouldInterceptRequest(view, request);
            }
            String path = uri.getPath();
            if (path == null) path = "/";
            try {
                if (path.startsWith("/app/")) {
                    return serveAsset(path.substring("/app/".length()));
                }
                if ("/api/bundles".equals(path)) {
                    String json = "{\"bundles\":" + store.listBundles().toString() + "}";
                    return jsonResponse(200, json);
                }
                if (path.startsWith("/api/bundles/")) {
                    List<String> segs = uri.getPathSegments();
                    // ["api", "bundles", uid, ...]
                    if (segs.size() >= 4) {
                        String uid = segs.get(2);
                        String sub = segs.get(3);
                        if ("data".equals(sub)) {
                            return jsonResponse(200, store.readBundlePayloadJson(uid));
                        }
                        if ("cell".equals(sub) && segs.size() >= 5) {
                            int ci = Integer.parseInt(segs.get(4));
                            return jsonResponse(200, store.readCellJson(uid, ci));
                        }
                        if ("page".equals(sub) && segs.size() >= 5) {
                            String pgToken = segs.get(4).replace(".jpg", "").replace(".png", "");
                            int pg = Integer.parseInt(pgToken);
                            int w = 1440;
                            String wq = uri.getQueryParameter("w");
                            if (wq != null) {
                                try { w = Integer.parseInt(wq); } catch (NumberFormatException ignored) {}
                            }
                            File pdf = store.getPdfFile(uid);
                            if (pdf == null) return jsonResponse(404, "{\"error\":\"PDF not bundled\"}");
                            File rendered = pdfRenderer.renderPage(uid, pdf, store.getPageCacheDir(uid), pg, w);
                            return fileResponse(rendered, "image/jpeg", true);
                        }
                        if ("asset".equals(sub) && segs.size() >= 5) {
                            String name = segs.get(4);
                            File asset = store.getAssetFile(uid, name);
                            if (asset == null) return jsonResponse(404, "{\"error\":\"Asset not found\"}");
                            return fileResponse(asset, SabhaStore.mimeForName(name), true);
                        }
                    }
                }
                return jsonResponse(404, "{\"error\":\"Not found\"}");
            } catch (Exception e) {
                String msg = e.getMessage() != null ? e.getMessage() : e.getClass().getSimpleName();
                return jsonResponse(500, "{\"error\":" + JSONObject.quote(msg) + "}");
            }
        }

        private WebResourceResponse serveAsset(String rel) throws Exception {
            if (rel.isEmpty() || rel.endsWith("/")) rel += "index.html";
            if (rel.contains("..")) return jsonResponse(400, "{\"error\":\"Invalid path\"}");
            InputStream in = getAssets().open("www/" + rel);
            String mime = SabhaStore.mimeForName(rel);
            String enc = (mime.startsWith("text/") || mime.contains("javascript") || mime.contains("json") || mime.contains("svg"))
                    ? "utf-8" : null;
            WebResourceResponse resp = new WebResourceResponse(mime, enc, 200, "OK", corsHeaders(false), in);
            return resp;
        }

        private WebResourceResponse jsonResponse(int status, String json) {
            byte[] bytes = json.getBytes(StandardCharsets.UTF_8);
            return new WebResourceResponse(
                    "application/json", "utf-8", status, status == 200 ? "OK" : "Error",
                    corsHeaders(false), new ByteArrayInputStream(bytes));
        }

        private WebResourceResponse fileResponse(File file, String mime, boolean cacheable) throws Exception {
            return new WebResourceResponse(
                    mime, null, 200, "OK",
                    corsHeaders(cacheable), new FileInputStream(file));
        }

        private Map<String, String> corsHeaders(boolean cacheable) {
            Map<String, String> h = new HashMap<>();
            h.put("Access-Control-Allow-Origin", "*");
            h.put("Cache-Control", cacheable ? "public, max-age=86400" : "no-store");
            return h;
        }
    }

    public final class SabhaBridge {
        @JavascriptInterface
        public void pickBundle() {
            runOnUiThread(() -> {
                try {
                    openDocLauncher.launch(new String[]{"*/*"});
                } catch (Exception e) {
                    Toast.makeText(MainActivity.this, "Cannot open file picker", Toast.LENGTH_SHORT).show();
                }
            });
        }

        @JavascriptInterface
        public String saveState(String uid, String stateJson) {
            try {
                store.saveState(uid, stateJson);
                return "ok";
            } catch (Exception e) {
                return "err:" + e.getMessage();
            }
        }

        @JavascriptInterface
        public String deleteBundle(String uid) {
            try {
                pdfRenderer.evict(uid);
                store.deleteBundle(uid);
                return "ok";
            } catch (Exception e) {
                return "err:" + e.getMessage();
            }
        }

        @JavascriptInterface
        public void setImmersive(boolean on) {
            runOnUiThread(() -> {
                WindowInsetsControllerCompat ctrl =
                        WindowCompat.getInsetsController(getWindow(), getWindow().getDecorView());
                if (ctrl == null) return;
                if (on) {
                    ctrl.setSystemBarsBehavior(
                            WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE);
                    ctrl.hide(WindowInsetsCompat.Type.systemBars());
                } else {
                    ctrl.show(WindowInsetsCompat.Type.systemBars());
                }
            });
        }

        @JavascriptInterface
        public void copyText(String text) {
            runOnUiThread(() -> {
                ClipboardManager cm = (ClipboardManager) getSystemService(Context.CLIPBOARD_SERVICE);
                if (cm != null) {
                    cm.setPrimaryClip(ClipData.newPlainText("Sabha Pocket", text));
                    Toast.makeText(MainActivity.this, "Copied to clipboard", Toast.LENGTH_SHORT).show();
                }
            });
        }

        @JavascriptInterface
        public void shareText(String text) {
            runOnUiThread(() -> {
                try {
                    Intent send = new Intent(Intent.ACTION_SEND);
                    send.setType("text/plain");
                    send.putExtra(Intent.EXTRA_TEXT, text);
                    startActivity(Intent.createChooser(send, "Share code"));
                } catch (Exception ignored) {
                }
            });
        }

        @JavascriptInterface
        public String consumePendingImport() {
            String uid = pendingOpenUid;
            pendingOpenUid = null;
            return uid != null ? uid : "";
        }

        @JavascriptInterface
        public String getAppVersion() {
            return "1.0.5";
        }
    }
}
