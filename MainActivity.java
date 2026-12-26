package com.soundtrack.music;

import android.Manifest;
import android.annotation.SuppressLint;
import android.content.ContentResolver;
import android.content.ContentUris;
import android.content.ContentValues;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.database.Cursor;
import android.graphics.Color;
import android.media.MediaScannerConnection;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.os.Handler;
import android.os.Looper;
import android.provider.MediaStore;
import android.view.Gravity;
import android.view.View;
import android.view.Window;
import android.webkit.JavascriptInterface;
import android.webkit.WebChromeClient;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ProgressBar;
import android.widget.TextView;
import android.widget.Toast;

import androidx.appcompat.app.AppCompatActivity;
import androidx.core.app.ActivityCompat;
import androidx.core.content.ContextCompat;

import com.chaquo.python.PyObject;
import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;

public class MainActivity extends AppCompatActivity {
    private static final int PORT = 18520;
    private static final String BASE_URL = "http://127.0.0.1:" + PORT + "/";
    private WebView webView;
    private LinearLayout splashView;
    private TextView splashStatus;
    private long lastBackPressed = 0;

    @SuppressLint({"SetJavaScriptEnabled", "JavascriptInterface"})
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        requestRuntimePermissions();
        registerMediaControlListener();
        pushMediaStateToService("自由音乐", "本地音源引擎已就绪", "自由音乐", "", false, 0L, 0L);

        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(Color.WHITE);

        webView = new WebView(this);
        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setDatabaseEnabled(true);
        settings.setMediaPlaybackRequiresUserGesture(false);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE);
        settings.setAllowFileAccess(false);
        settings.setCacheMode(WebSettings.LOAD_DEFAULT);

        webView.setWebChromeClient(new WebChromeClient());
        webView.setWebViewClient(new WebViewClient() {
            @Override
            public void onPageFinished(WebView view, String url) {
                super.onPageFinished(view, url);
                if (splashView != null) {
                    splashView.setVisibility(View.GONE);
                }
            }
        });
        webView.addJavascriptInterface(new AndroidBridge(), "AndroidBridge");
        root.addView(webView, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT));

        splashView = new LinearLayout(this);
        splashView.setOrientation(LinearLayout.VERTICAL);
        splashView.setGravity(Gravity.CENTER);
        splashView.setBackgroundColor(Color.WHITE);

        TextView logo = new TextView(this);
        logo.setText("♪ 自由音乐");
        logo.setTextSize(30);
        logo.setTextColor(Color.parseColor("#22D59C"));
        logo.getPaint().setFakeBoldText(true);
        splashView.addView(logo, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                LinearLayout.LayoutParams.WRAP_CONTENT));

        ProgressBar pb = new ProgressBar(this);
        LinearLayout.LayoutParams pbLp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                LinearLayout.LayoutParams.WRAP_CONTENT);
        pbLp.topMargin = 48;
        splashView.addView(pb, pbLp);

        splashStatus = new TextView(this);
        splashStatus.setText("正在启动自由音乐 v5.4 音频引擎...");
        splashStatus.setTextSize(14);
        splashStatus.setTextColor(Color.parseColor("#888888"));
        LinearLayout.LayoutParams stLp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                LinearLayout.LayoutParams.WRAP_CONTENT);
        stLp.topMargin = 24;
        splashView.addView(splashStatus, stLp);

        root.addView(splashView, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT));

        setContentView(root);

        startPythonServerAndLoad();
    }

    private void registerMediaControlListener() {
        MusicKeepAliveService.setActionListener(new MusicKeepAliveService.MediaActionListener() {
            @Override
            public void onMediaAction(String action) {
                runOnUiThread(() -> {
                    if (webView != null) {
                        String safe = action.replaceAll("[^a-z]", "");
                        webView.evaluateJavascript(
                                "window.__mediaControl && window.__mediaControl('" + safe + "');",
                                null
                        );
                    }
                });
            }

            @Override
            public void onMediaSeekTo(long positionMs) {
                runOnUiThread(() -> {
                    if (webView != null) {
                        double sec = positionMs / 1000.0;
                        webView.evaluateJavascript(
                                "window.__mediaSeek && window.__mediaSeek(" + sec + ");",
                                null
                        );
                    }
                });
            }

            @Override
            public void onAudioDuck(boolean ducked) {
                runOnUiThread(() -> {
                    if (webView != null) {
                        webView.evaluateJavascript(
                                "window.__mediaDuck && window.__mediaDuck(" + (ducked ? "true" : "false") + ");",
                                null
                        );
                    }
                });
            }
        });
    }

    @Override
    protected void onDestroy() {
        if (isFinishing()) {
            MusicKeepAliveService.setActionListener(null);
            try {
                stopService(new Intent(this, MusicKeepAliveService.class));
            } catch (Exception ignored) {
            }
        }
        super.onDestroy();
    }

    private void requestRuntimePermissions() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
                    != PackageManager.PERMISSION_GRANTED) {
                ActivityCompat.requestPermissions(this,
                        new String[]{Manifest.permission.POST_NOTIFICATIONS}, 101);
            }
        } else if (Build.VERSION.SDK_INT <= Build.VERSION_CODES.P) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.WRITE_EXTERNAL_STORAGE)
                    != PackageManager.PERMISSION_GRANTED) {
                ActivityCompat.requestPermissions(this,
                        new String[]{Manifest.permission.WRITE_EXTERNAL_STORAGE}, 102);
            }
        }
    }

    private void pushMediaStateToService(
            String title,
            String artist,
            String album,
            String coverUrl,
            boolean playing,
            long positionMs,
            long durationMs
    ) {
        try {
            Intent intent = new Intent(this, MusicKeepAliveService.class);
            intent.setAction(MusicKeepAliveService.ACTION_UPDATE);
            intent.putExtra(MusicKeepAliveService.EXTRA_TITLE, title != null ? title : "自由音乐");
            intent.putExtra(MusicKeepAliveService.EXTRA_ARTIST, artist != null ? artist : "");
            intent.putExtra(MusicKeepAliveService.EXTRA_ALBUM, album != null ? album : "自由音乐");
            intent.putExtra(MusicKeepAliveService.EXTRA_COVER_URL, coverUrl != null ? coverUrl : "");
            intent.putExtra(MusicKeepAliveService.EXTRA_PLAYING, playing);
            intent.putExtra(MusicKeepAliveService.EXTRA_POSITION, positionMs);
            intent.putExtra(MusicKeepAliveService.EXTRA_DURATION, durationMs);
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                startForegroundService(intent);
            } else {
                startService(intent);
            }
        } catch (Exception ignored) {
        }
    }

    private void startPythonServerAndLoad() {
        new Thread(() -> {
            try {
                if (!Python.isStarted()) {
                    Python.start(new AndroidPlatform(this));
                }
                Python py = Python.getInstance();
                PyObject serverMod = py.getModule("server");
                String cacheDir = getCacheDir().getAbsolutePath();
                serverMod.callAttr("start_server_async", PORT, cacheDir);

                boolean ready = false;
                for (int i = 0; i < 80; i++) {
                    if (checkServerReady()) {
                        ready = true;
                        break;
                    }
                    Thread.sleep(250);
                }

                final boolean isReady = ready;
                runOnUiThread(() -> {
                    if (isReady) {
                        webView.loadUrl(BASE_URL);
                    } else {
                        splashStatus.setText("引擎启动超时，请重启应用重试");
                    }
                });
            } catch (Exception e) {
                final String msg = e.getMessage();
                runOnUiThread(() -> splashStatus.setText("启动失败: " + msg));
            }
        }).start();
    }

    private boolean checkServerReady() {
        try {
            HttpURLConnection conn = (HttpURLConnection) new URL(BASE_URL + "api/health").openConnection();
            conn.setConnectTimeout(400);
            conn.setReadTimeout(400);
            int code = conn.getResponseCode();
            conn.disconnect();
            return code == 200;
        } catch (Exception e) {
            return false;
        }
    }

    @Override
    public void onBackPressed() {
        if (webView != null) {
            webView.evaluateJavascript(
                    "(function(){ return window.__handleAndroidBack ? window.__handleAndroidBack() : false; })()",
                    value -> {
                        if ("true".equals(value)) {
                            return;
                        }
                        long now = System.currentTimeMillis();
                        if (now - lastBackPressed < 2000) {
                            moveTaskToBack(true);
                        } else {
                            lastBackPressed = now;
                            Toast.makeText(MainActivity.this, "再按一次退至后台播放", Toast.LENGTH_SHORT).show();
                        }
                    });
        } else {
            super.onBackPressed();
        }
    }

    private String guessMimeType(String fileName) {
        String lower = fileName.toLowerCase();
        if (lower.endsWith(".flac")) return "audio/flac";
        if (lower.endsWith(".m4a")) return "audio/mp4";
        if (lower.endsWith(".ogg")) return "audio/ogg";
        if (lower.endsWith(".wav")) return "audio/wav";
        return "audio/mpeg";
    }

    private String scanLocalDownloadsJson() {
        JSONArray arr = new JSONArray();
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                ContentResolver resolver = getContentResolver();
                String[] proj = new String[]{
                        MediaStore.Audio.Media._ID,
                        MediaStore.Audio.Media.DISPLAY_NAME,
                        MediaStore.Audio.Media.SIZE,
                        MediaStore.Audio.Media.DATE_ADDED
                };
                String sel = MediaStore.Audio.Media.RELATIVE_PATH + " LIKE ?";
                String[] args = new String[]{"%ZiyouMusic%"};
                try (Cursor cursor = resolver.query(
                        MediaStore.Audio.Media.EXTERNAL_CONTENT_URI,
                        proj, sel, args, MediaStore.Audio.Media.DATE_ADDED + " DESC")) {
                    if (cursor != null) {
                        int idCol = cursor.getColumnIndexOrThrow(MediaStore.Audio.Media._ID);
                        int nameCol = cursor.getColumnIndexOrThrow(MediaStore.Audio.Media.DISPLAY_NAME);
                        int sizeCol = cursor.getColumnIndexOrThrow(MediaStore.Audio.Media.SIZE);
                        while (cursor.moveToNext()) {
                            long id = cursor.getLong(idCol);
                            String displayName = cursor.getString(nameCol);
                            long size = cursor.getLong(sizeCol);
                            if (displayName == null || size < 50000) continue;
                            Uri contentUri = ContentUris.withAppendedId(MediaStore.Audio.Media.EXTERNAL_CONTENT_URI, id);
                            arr.put(makeLocalSongJson(displayName, contentUri.toString(), size));
                        }
                    }
                }
            } else {
                File dir = new File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_MUSIC), "ZiyouMusic");
                if (dir.exists() && dir.isDirectory()) {
                    File[] files = dir.listFiles();
                    if (files != null) {
                        for (File f : files) {
                            if (f.isFile() && f.length() >= 50000) {
                                arr.put(makeLocalSongJson(f.getName(), Uri.fromFile(f).toString(), f.length()));
                            }
                        }
                    }
                }
            }
        } catch (Exception ignored) {
        }
        return arr.toString();
    }

    private JSONObject makeLocalSongJson(String fileName, String uriStr, long sizeBytes) {
        JSONObject o = new JSONObject();
        try {
            String base = fileName;
            String ext = "mp3";
            int dot = fileName.lastIndexOf('.');
            if (dot > 0) {
                base = fileName.substring(0, dot);
                ext = fileName.substring(dot + 1).toLowerCase();
            }
            String artist = "本地歌曲";
            String name = base;
            int sep = base.indexOf(" - ");
            if (sep > 0 && sep + 3 < base.length()) {
                artist = base.substring(0, sep).trim();
                name = base.substring(sep + 3).trim();
            }
            String q = ext.equals("flac") || ext.equals("wav") ? "SQ" : "HQ";
            o.put("id", "local_" + Math.abs(uriStr.hashCode()));
            o.put("name", name);
            o.put("artist", artist);
            o.put("album", "本地已下载");
            o.put("ext", ext);
            o.put("quality", q);
            o.put("source", "local");
            o.put("source_label", "本地离线");
            o.put("local_uri", uriStr);
            o.put("file_name", fileName);
            o.put("size", String.format("%.1fMB", sizeBytes / (1024.0 * 1024.0)));
        } catch (Exception ignored) {
        }
        return o;
    }

    private String copyLocalUriToCache(String uriStr, String fileName) {
        try {
            File cacheSub = new File(getCacheDir(), "local_play");
            if (!cacheSub.exists()) cacheSub.mkdirs();
            String safeName = fileName.replaceAll("[^a-zA-Z0-9._\\-\\u4e00-\\u9fa5]", "_");
            if (safeName.isEmpty()) safeName = "track.mp3";
            String outName = Math.abs(uriStr.hashCode()) + "_" + safeName;
            File dst = new File(cacheSub, outName);
            if (!dst.exists() || dst.length() < 50000) {
                // Keep cache tidy (max 15 cached local playback files)
                File[] existing = cacheSub.listFiles();
                if (existing != null && existing.length > 15) {
                    for (File old : existing) {
                        old.delete();
                    }
                }
                Uri uri = Uri.parse(uriStr);
                try (InputStream in = getContentResolver().openInputStream(uri);
                     OutputStream out = new FileOutputStream(dst)) {
                    if (in == null) return "";
                    byte[] buf = new byte[32768];
                    int n;
                    while ((n = in.read(buf)) > 0) {
                        out.write(buf, 0, n);
                    }
                    out.flush();
                }
            }
            return outName;
        } catch (Exception e) {
            return "";
        }
    }

    private void downloadViaMediaStore(String downloadApiUrl, String fileName) {
        String safeName = fileName.replaceAll("[\\\\/:*?\"<>|]", "_").trim();
        if (safeName.isEmpty()) safeName = "song.mp3";
        final String finalName = safeName;

        new Handler(Looper.getMainLooper()).post(() ->
                Toast.makeText(MainActivity.this, "开始下载：" + finalName, Toast.LENGTH_SHORT).show());

        new Thread(() -> {
            HttpURLConnection conn = null;
            InputStream in = null;
            OutputStream out = null;
            Uri createdUri = null;
            File legacyTarget = null;
            try {
                conn = (HttpURLConnection) new URL(downloadApiUrl).openConnection();
                conn.setConnectTimeout(15000);
                conn.setReadTimeout(60000);
                conn.setInstanceFollowRedirects(true);
                int code = conn.getResponseCode();
                if (code < 200 || code >= 300) {
                    throw new RuntimeException("音源返回异常 HTTP " + code);
                }
                in = conn.getInputStream();

                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                    ContentResolver resolver = getContentResolver();
                    ContentValues values = new ContentValues();
                    values.put(MediaStore.MediaColumns.DISPLAY_NAME, finalName);
                    values.put(MediaStore.MediaColumns.MIME_TYPE, guessMimeType(finalName));
                    values.put(MediaStore.MediaColumns.RELATIVE_PATH, Environment.DIRECTORY_MUSIC + "/ZiyouMusic");
                    values.put(MediaStore.Audio.Media.IS_PENDING, 1);

                    createdUri = resolver.insert(MediaStore.Audio.Media.EXTERNAL_CONTENT_URI, values);
                    if (createdUri == null) {
                        throw new RuntimeException("无法创建系统音乐目录文件");
                    }
                    out = resolver.openOutputStream(createdUri);
                    if (out == null) {
                        throw new RuntimeException("无法打开输出流");
                    }
                    byte[] buf = new byte[32768];
                    int n;
                    long total = 0;
                    while ((n = in.read(buf)) > 0) {
                        out.write(buf, 0, n);
                        total += n;
                    }
                    out.flush();
                    out.close();
                    out = null;

                    if (total < 450000 && !finalName.toLowerCase().endsWith(".m4a")) {
                        resolver.delete(createdUri, null, null);
                        createdUri = null;
                        throw new RuntimeException("音频异常过短（可能为版权提示音），请换源重试");
                    }

                    ContentValues done = new ContentValues();
                    done.put(MediaStore.Audio.Media.IS_PENDING, 0);
                    resolver.update(createdUri, done, null, null);
                } else {
                    File dir = new File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_MUSIC), "ZiyouMusic");
                    if (!dir.exists()) dir.mkdirs();
                    legacyTarget = new File(dir, finalName);
                    out = new FileOutputStream(legacyTarget);
                    byte[] buf = new byte[32768];
                    int n;
                    long total = 0;
                    while ((n = in.read(buf)) > 0) {
                        out.write(buf, 0, n);
                        total += n;
                    }
                    out.flush();
                    out.close();
                    out = null;
                    if (total < 450000 && !finalName.toLowerCase().endsWith(".m4a")) {
                        legacyTarget.delete();
                        throw new RuntimeException("音频异常过短（可能为版权提示音），请换源重试");
                    }
                    MediaScannerConnection.scanFile(MainActivity.this,
                            new String[]{legacyTarget.getAbsolutePath()}, null, null);
                }

                runOnUiThread(() -> {
                    Toast.makeText(MainActivity.this, "✅ 已保存到本地：Music/ZiyouMusic/" + finalName, Toast.LENGTH_LONG).show();
                    if (webView != null) {
                        webView.evaluateJavascript("window.__refreshLocalDownloads && window.__refreshLocalDownloads();", null);
                    }
                });
            } catch (Exception e) {
                if (createdUri != null && Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                    try {
                        getContentResolver().delete(createdUri, null, null);
                    } catch (Exception ignored) {}
                }
                if (legacyTarget != null && legacyTarget.exists()) {
                    try { legacyTarget.delete(); } catch (Exception ignored) {}
                }
                final String err = e.getMessage();
                runOnUiThread(() ->
                        Toast.makeText(MainActivity.this, "下载失败：" + err, Toast.LENGTH_LONG).show());
            } finally {
                try { if (in != null) in.close(); } catch (Exception ignored) {}
                try { if (out != null) out.close(); } catch (Exception ignored) {}
                if (conn != null) conn.disconnect();
            }
        }).start();
    }

    private class AndroidBridge {
        @JavascriptInterface
        public void showToast(String msg) {
            new Handler(Looper.getMainLooper()).post(() ->
                    Toast.makeText(MainActivity.this, msg, Toast.LENGTH_SHORT).show());
        }

        @JavascriptInterface
        public void updateMediaSession(
                String title,
                String artist,
                String album,
                String coverUrl,
                boolean playing,
                long positionMs,
                long durationMs
        ) {
            new Handler(Looper.getMainLooper()).post(() ->
                    pushMediaStateToService(title, artist, album, coverUrl, playing, positionMs, durationMs));
        }

        @JavascriptInterface
        public void updateNotification(String title, String artist) {
            new Handler(Looper.getMainLooper()).post(() ->
                    pushMediaStateToService(title, artist, "自由音乐", "", true, 0L, 0L));
        }

        @JavascriptInterface
        public void setPlaybackState(String title, String artist, boolean playing) {
            new Handler(Looper.getMainLooper()).post(() ->
                    pushMediaStateToService(title, artist, "自由音乐", "", playing, 0L, 0L));
        }

        @JavascriptInterface
        public void setStatusBarTheme(boolean dark) {
            new Handler(Looper.getMainLooper()).post(() -> {
                Window window = getWindow();
                if (dark) {
                    window.setStatusBarColor(Color.parseColor("#0D0F12"));
                    window.setNavigationBarColor(Color.parseColor("#12151B"));
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
                        View decor = window.getDecorView();
                        decor.setSystemUiVisibility(decor.getSystemUiVisibility() & ~View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR);
                    }
                } else {
                    window.setStatusBarColor(Color.WHITE);
                    window.setNavigationBarColor(Color.WHITE);
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
                        View decor = window.getDecorView();
                        decor.setSystemUiVisibility(decor.getSystemUiVisibility() | View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR);
                    }
                }
            });
        }

        @JavascriptInterface
        public void downloadSong(String downloadApiUrl, String fileName) {
            downloadViaMediaStore(downloadApiUrl, fileName);
        }

        @JavascriptInterface
        public String listLocalDownloads() {
            return scanLocalDownloadsJson();
        }

        @JavascriptInterface
        public String prepareLocalAudio(String uriStr, String fileName) {
            return copyLocalUriToCache(uriStr, fileName);
        }
    }
}
