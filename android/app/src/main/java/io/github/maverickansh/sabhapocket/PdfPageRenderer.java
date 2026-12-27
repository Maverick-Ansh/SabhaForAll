package io.github.maverickansh.sabhapocket;

import android.graphics.Bitmap;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.pdf.PdfRenderer;
import android.os.ParcelFileDescriptor;

import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;

/**
 * 100% offline native Android PDF page renderer backed by {@link PdfRenderer}
 * with on-disk JPEG page caching so scrolling an entire arXiv paper is instant.
 */
public final class PdfPageRenderer {
    private final Object lock = new Object();
    private String openUid = null;
    private ParcelFileDescriptor openPfd = null;
    private PdfRenderer openRenderer = null;

    public File renderPage(String uid, File pdfFile, File cacheDir, int pageOneIndexed, int targetWidthPx) throws IOException {
        int clampedW = Math.max(720, Math.min(2048, targetWidthPx));
        File outFile = new File(cacheDir, "p_" + pageOneIndexed + "_" + clampedW + ".jpg");
        if (outFile.isFile() && outFile.length() > 128) {
            return outFile;
        }
        synchronized (lock) {
            if (outFile.isFile() && outFile.length() > 128) {
                return outFile;
            }
            ensureOpenLocked(uid, pdfFile);
            int idx = pageOneIndexed - 1;
            if (idx < 0 || idx >= openRenderer.getPageCount()) {
                throw new IOException("Page out of range: " + pageOneIndexed);
            }
            try (PdfRenderer.Page page = openRenderer.openPage(idx)) {
                int pw = Math.max(1, page.getWidth());
                int ph = Math.max(1, page.getHeight());
                float scale = (float) clampedW / (float) pw;
                int bw = Math.max(1, Math.round(pw * scale));
                int bh = Math.max(1, Math.round(ph * scale));
                Bitmap bmp = Bitmap.createBitmap(bw, bh, Bitmap.Config.ARGB_8888);
                try {
                    Canvas canvas = new Canvas(bmp);
                    canvas.drawColor(Color.WHITE);
                    page.render(bmp, null, null, PdfRenderer.Page.RENDER_MODE_FOR_DISPLAY);
                    File tmp = new File(cacheDir, "p_" + pageOneIndexed + "_" + clampedW + ".tmp");
                    try (FileOutputStream fos = new FileOutputStream(tmp)) {
                        bmp.compress(Bitmap.CompressFormat.JPEG, 88, fos);
                    }
                    if (!tmp.renameTo(outFile)) {
                        try (FileOutputStream fos = new FileOutputStream(outFile)) {
                            bmp.compress(Bitmap.CompressFormat.JPEG, 88, fos);
                        }
                        tmp.delete();
                    }
                } finally {
                    bmp.recycle();
                }
            }
        }
        return outFile;
    }

    public void evict(String uid) {
        synchronized (lock) {
            if (uid != null && uid.equals(openUid)) {
                closeLocked();
            }
        }
    }

    public void close() {
        synchronized (lock) {
            closeLocked();
        }
    }

    private void ensureOpenLocked(String uid, File pdfFile) throws IOException {
        if (uid.equals(openUid) && openRenderer != null) return;
        closeLocked();
        openPfd = ParcelFileDescriptor.open(pdfFile, ParcelFileDescriptor.MODE_READ_ONLY);
        openRenderer = new PdfRenderer(openPfd);
        openUid = uid;
    }

    private void closeLocked() {
        openUid = null;
        if (openRenderer != null) {
            try { openRenderer.close(); } catch (Exception ignored) {}
            openRenderer = null;
        }
        if (openPfd != null) {
            try { openPfd.close(); } catch (Exception ignored) {}
            openPfd = null;
        }
    }
}
