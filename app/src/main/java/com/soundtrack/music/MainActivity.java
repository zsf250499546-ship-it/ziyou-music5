package com.soundtrack.music;

import android.Manifest;
import android.annotation.SuppressLint;
import android.content.ContentResolver;
import android.content.ContentValues;
import android.content.Intent;
import android.content.pm.PackageManager;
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
        startKeepAliveService("自由音乐", "本地 MusicDL 引擎已就绪", false);

        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(Color.WHITE);

        webView = new WebView(this);
        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setDatabaseEnabled(true);
        settings.setMediaPlaybackRequiresUserGesture(false);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_ALWAYS_ALLOW);
        settings.setAllowFileAccess(true);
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
        splashStatus.setText("正在启动自由音乐 v5.0 音频引擎...");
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

    @Override
    protected void onDestroy() {
        if (isFinishing()) {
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

    private void startKeepAliveService(String title, String artist, boolean playing) {
        try {
            Intent intent = new Intent(this, MusicKeepAliveService.class);
            intent.putExtra(MusicKeepAliveService.EXTRA_TITLE, title);
            intent.putExtra(MusicKeepAliveService.EXTRA_ARTIST, artist);
            intent.putExtra(MusicKeepAliveService.EXTRA_PLAYING, playing);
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

                    if (total < 4096) {
                        resolver.delete(createdUri, null, null);
                        createdUri = null;
                        throw new RuntimeException("音频文件无效或已被版权拦截");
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
                    if (total < 4096) {
                        legacyTarget.delete();
                        throw new RuntimeException("音频文件无效或已被版权拦截");
                    }
                    MediaScannerConnection.scanFile(MainActivity.this,
                            new String[]{legacyTarget.getAbsolutePath()}, null, null);
                }

                runOnUiThread(() ->
                        Toast.makeText(MainActivity.this, "✅ 已保存到 Music/ZiyouMusic/" + finalName, Toast.LENGTH_LONG).show());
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
        public void updateNotification(String title, String artist) {
            new Handler(Looper.getMainLooper()).post(() ->
                    startKeepAliveService(title, artist, true));
        }

        @JavascriptInterface
        public void setPlaybackState(String title, String artist, boolean playing) {
            new Handler(Looper.getMainLooper()).post(() ->
                    startKeepAliveService(title, artist, playing));
        }

        @JavascriptInterface
        public void setStatusBarTheme(boolean dark) {
            new Handler(Looper.getMainLooper()).post(() -> {
                Window window = getWindow();
                if (dark) {
                    window.setStatusBarColor(Color.parseColor("#121212"));
                    window.setNavigationBarColor(Color.parseColor("#181818"));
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
    }
}
