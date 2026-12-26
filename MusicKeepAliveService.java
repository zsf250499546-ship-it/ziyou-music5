package com.soundtrack.music;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.pm.ServiceInfo;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.media.AudioAttributes;
import android.media.AudioFocusRequest;
import android.media.AudioManager;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.os.PowerManager;
import android.support.v4.media.MediaMetadataCompat;
import android.support.v4.media.session.MediaSessionCompat;
import android.support.v4.media.session.PlaybackStateCompat;

import androidx.annotation.Nullable;
import androidx.core.app.NotificationCompat;
import androidx.core.content.ContextCompat;

import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

public class MusicKeepAliveService extends Service {
    public static final String CHANNEL_ID = "ziyou_media_playback_channel_v2";
    public static final int NOTIF_ID = 1001;

    public static final String ACTION_UPDATE = "com.soundtrack.music.ACTION_UPDATE";
    public static final String ACTION_PREV = "com.soundtrack.music.ACTION_PREV";
    public static final String ACTION_TOGGLE = "com.soundtrack.music.ACTION_TOGGLE";
    public static final String ACTION_NEXT = "com.soundtrack.music.ACTION_NEXT";

    public static final String EXTRA_TITLE = "title";
    public static final String EXTRA_ARTIST = "artist";
    public static final String EXTRA_ALBUM = "album";
    public static final String EXTRA_COVER_URL = "cover_url";
    public static final String EXTRA_PLAYING = "playing";
    public static final String EXTRA_POSITION = "position";
    public static final String EXTRA_DURATION = "duration";

    public interface MediaActionListener {
        void onMediaAction(String action);
        void onMediaSeekTo(long positionMs);
        void onAudioDuck(boolean ducked);
    }

    private static volatile MediaActionListener actionListener;

    public static void setActionListener(MediaActionListener listener) {
        actionListener = listener;
    }

    private PowerManager.WakeLock wakeLock;
    private MediaSessionCompat mediaSession;
    private NotificationManager notificationManager;
    private AudioManager audioManager;
    private AudioFocusRequest audioFocusRequest;
    private boolean hasAudioFocus = false;
    private boolean noisyReceiverRegistered = false;

    private final ExecutorService artExecutor = Executors.newSingleThreadExecutor();
    private final Handler mainHandler = new Handler(Looper.getMainLooper());

    private String curTitle = "自由音乐";
    private String curArtist = "本地音源引擎已就绪";
    private String curAlbum = "自由音乐";
    private String curCoverUrl = "";
    private Bitmap curCoverBitmap = null;
    private boolean curPlaying = false;
    private long curPositionMs = 0L;
    private long curDurationMs = 0L;

    // Auto-pause when wired headphones unplug or Bluetooth earbuds disconnect
    private final BroadcastReceiver noisyReceiver = new BroadcastReceiver() {
        @Override
        public void onReceive(Context context, Intent intent) {
            if (AudioManager.ACTION_AUDIO_BECOMING_NOISY.equals(intent.getAction())) {
                if (curPlaying) {
                    dispatchAction("pause");
                }
            }
        }
    };

    private final AudioManager.OnAudioFocusChangeListener focusChangeListener = focusChange -> {
        if (focusChange == AudioManager.AUDIOFOCUS_LOSS
                || focusChange == AudioManager.AUDIOFOCUS_LOSS_TRANSIENT) {
            hasAudioFocus = false;
            if (curPlaying) {
                dispatchAction("pause");
            }
        } else if (focusChange == AudioManager.AUDIOFOCUS_LOSS_TRANSIENT_CAN_DUCK) {
            MediaActionListener l = actionListener;
            if (l != null) l.onAudioDuck(true);
        } else if (focusChange == AudioManager.AUDIOFOCUS_GAIN) {
            hasAudioFocus = true;
            MediaActionListener l = actionListener;
            if (l != null) l.onAudioDuck(false);
        }
    };

    @Override
    public void onCreate() {
        super.onCreate();
        notificationManager = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
        audioManager = (AudioManager) getSystemService(Context.AUDIO_SERVICE);
        createNotificationChannel();

        PowerManager pm = (PowerManager) getSystemService(Context.POWER_SERVICE);
        if (pm != null) {
            wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "ZiyouMusic::PlaybackWakeLock");
            wakeLock.setReferenceCounted(false);
        }

        try {
            IntentFilter noisyFilter = new IntentFilter(AudioManager.ACTION_AUDIO_BECOMING_NOISY);
            ContextCompat.registerReceiver(this, noisyReceiver, noisyFilter, ContextCompat.RECEIVER_NOT_EXPORTED);
            noisyReceiverRegistered = true;
        } catch (Exception ignored) {
        }

        mediaSession = new MediaSessionCompat(this, "ZiyouMusicMediaSession");
        mediaSession.setFlags(
                MediaSessionCompat.FLAG_HANDLES_MEDIA_BUTTONS
                        | MediaSessionCompat.FLAG_HANDLES_TRANSPORT_CONTROLS
        );
        mediaSession.setCallback(new MediaSessionCompat.Callback() {
            @Override
            public void onPlay() {
                dispatchAction("play");
            }

            @Override
            public void onPause() {
                dispatchAction("pause");
            }

            @Override
            public void onSkipToNext() {
                dispatchAction("next");
            }

            @Override
            public void onSkipToPrevious() {
                dispatchAction("prev");
            }

            @Override
            public void onSeekTo(long pos) {
                curPositionMs = Math.max(0L, pos);
                updateMediaSessionState();
                MediaActionListener l = actionListener;
                if (l != null) {
                    l.onMediaSeekTo(curPositionMs);
                }
            }
        });
        mediaSession.setActive(true);
    }

    private void requestFocusIfNeeded() {
        if (audioManager == null || hasAudioFocus) return;
        try {
            int res;
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                AudioAttributes attrs = new AudioAttributes.Builder()
                        .setUsage(AudioAttributes.USAGE_MEDIA)
                        .setContentType(AudioAttributes.CONTENT_TYPE_MUSIC)
                        .build();
                audioFocusRequest = new AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN)
                        .setAudioAttributes(attrs)
                        .setAcceptsDelayedFocusGain(false)
                        .setOnAudioFocusChangeListener(focusChangeListener, mainHandler)
                        .build();
                res = audioManager.requestAudioFocus(audioFocusRequest);
            } else {
                res = audioManager.requestAudioFocus(
                        focusChangeListener,
                        AudioManager.STREAM_MUSIC,
                        AudioManager.AUDIOFOCUS_GAIN
                );
            }
            hasAudioFocus = (res == AudioManager.AUDIOFOCUS_REQUEST_GRANTED);
        } catch (Exception ignored) {
        }
    }

    private void abandonFocus() {
        if (audioManager == null || !hasAudioFocus) return;
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && audioFocusRequest != null) {
                audioManager.abandonAudioFocusRequest(audioFocusRequest);
            } else {
                audioManager.abandonAudioFocus(focusChangeListener);
            }
        } catch (Exception ignored) {
        }
        hasAudioFocus = false;
    }

    private void dispatchAction(String cmd) {
        MediaActionListener l = actionListener;
        if (l != null) {
            l.onMediaAction(cmd);
        }
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent != null) {
            String action = intent.getAction();
            if (ACTION_PREV.equals(action)) {
                dispatchAction("prev");
                postForegroundNotification();
                return START_NOT_STICKY;
            } else if (ACTION_TOGGLE.equals(action)) {
                dispatchAction("toggle");
                postForegroundNotification();
                return START_NOT_STICKY;
            } else if (ACTION_NEXT.equals(action)) {
                dispatchAction("next");
                postForegroundNotification();
                return START_NOT_STICKY;
            }

            if (intent.hasExtra(EXTRA_TITLE)) {
                String t = intent.getStringExtra(EXTRA_TITLE);
                if (t != null && !t.isEmpty()) curTitle = t;
            }
            if (intent.hasExtra(EXTRA_ARTIST)) {
                String a = intent.getStringExtra(EXTRA_ARTIST);
                if (a != null) curArtist = a;
            }
            if (intent.hasExtra(EXTRA_ALBUM)) {
                String al = intent.getStringExtra(EXTRA_ALBUM);
                if (al != null) curAlbum = al;
            }
            if (intent.hasExtra(EXTRA_PLAYING)) {
                curPlaying = intent.getBooleanExtra(EXTRA_PLAYING, false);
            }
            if (intent.hasExtra(EXTRA_POSITION)) {
                curPositionMs = Math.max(0L, intent.getLongExtra(EXTRA_POSITION, 0L));
            }
            if (intent.hasExtra(EXTRA_DURATION)) {
                curDurationMs = Math.max(0L, intent.getLongExtra(EXTRA_DURATION, 0L));
            }
            if (intent.hasExtra(EXTRA_COVER_URL)) {
                String newCover = intent.getStringExtra(EXTRA_COVER_URL);
                if (newCover == null) newCover = "";
                if (!newCover.equals(curCoverUrl)) {
                    curCoverUrl = newCover;
                    if (newCover.startsWith("http")) {
                        fetchCoverAsync(newCover);
                    } else {
                        curCoverBitmap = null;
                    }
                }
            }
        }

        if (curPlaying) {
            requestFocusIfNeeded();
        } else {
            abandonFocus();
        }

        if (wakeLock != null) {
            if (curPlaying && !wakeLock.isHeld()) {
                wakeLock.acquire(4 * 60 * 60 * 1000L);
            } else if (!curPlaying && wakeLock.isHeld()) {
                try {
                    wakeLock.release();
                } catch (Exception ignored) {
                }
            }
        }

        updateMediaSessionMetadata();
        updateMediaSessionState();
        postForegroundNotification();
        return START_NOT_STICKY;
    }

    private void fetchCoverAsync(final String urlStr) {
        artExecutor.execute(() -> {
            HttpURLConnection conn = null;
            InputStream in = null;
            try {
                String fetchUrl = urlStr.startsWith("http://") ? ("https://" + urlStr.substring(7)) : urlStr;
                conn = (HttpURLConnection) new URL(fetchUrl).openConnection();
                conn.setConnectTimeout(5000);
                conn.setReadTimeout(5000);
                conn.setInstanceFollowRedirects(true);
                conn.setRequestProperty("User-Agent", "Mozilla/5.0 (Linux; Android 14)");
                if (conn.getResponseCode() == 200) {
                    in = conn.getInputStream();
                    Bitmap raw = BitmapFactory.decodeStream(in);
                    if (raw != null) {
                        Bitmap scaled = Bitmap.createScaledBitmap(raw, 256, 256, true);
                        if (scaled != raw) raw.recycle();
                        mainHandler.post(() -> {
                            if (urlStr.equals(curCoverUrl)) {
                                curCoverBitmap = scaled;
                                updateMediaSessionMetadata();
                                updateNotificationOnly();
                            }
                        });
                    }
                }
            } catch (Exception ignored) {
            } finally {
                try { if (in != null) in.close(); } catch (Exception ignored) {}
                if (conn != null) conn.disconnect();
            }
        });
    }

    private void updateMediaSessionMetadata() {
        if (mediaSession == null) return;
        MediaMetadataCompat.Builder meta = new MediaMetadataCompat.Builder()
                .putString(MediaMetadataCompat.METADATA_KEY_TITLE, curTitle)
                .putString(MediaMetadataCompat.METADATA_KEY_ARTIST, curArtist)
                .putString(MediaMetadataCompat.METADATA_KEY_ALBUM, curAlbum);
        if (curDurationMs > 0) {
            meta.putLong(MediaMetadataCompat.METADATA_KEY_DURATION, curDurationMs);
        }
        if (curCoverBitmap != null && !curCoverBitmap.isRecycled()) {
            meta.putBitmap(MediaMetadataCompat.METADATA_KEY_ALBUM_ART, curCoverBitmap);
            meta.putBitmap(MediaMetadataCompat.METADATA_KEY_ART, curCoverBitmap);
        }
        mediaSession.setMetadata(meta.build());
    }

    private void updateMediaSessionState() {
        if (mediaSession == null) return;
        long actions = PlaybackStateCompat.ACTION_PLAY
                | PlaybackStateCompat.ACTION_PAUSE
                | PlaybackStateCompat.ACTION_PLAY_PAUSE
                | PlaybackStateCompat.ACTION_SKIP_TO_PREVIOUS
                | PlaybackStateCompat.ACTION_SKIP_TO_NEXT
                | PlaybackStateCompat.ACTION_SEEK_TO;
        int state = curPlaying ? PlaybackStateCompat.STATE_PLAYING : PlaybackStateCompat.STATE_PAUSED;
        float speed = curPlaying ? 1.0f : 0.0f;
        PlaybackStateCompat playbackState = new PlaybackStateCompat.Builder()
                .setActions(actions)
                .setState(state, curPositionMs, speed)
                .build();
        mediaSession.setPlaybackState(playbackState);
    }

    private PendingIntent makeServiceActionIntent(String action, int reqCode) {
        Intent intent = new Intent(this, MusicKeepAliveService.class);
        intent.setAction(action);
        int flags = PendingIntent.FLAG_UPDATE_CURRENT;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            flags |= PendingIntent.FLAG_IMMUTABLE;
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            return PendingIntent.getForegroundService(this, reqCode, intent, flags);
        }
        return PendingIntent.getService(this, reqCode, intent, flags);
    }

    private Notification buildMediaNotification() {
        Intent openIntent = new Intent(this, MainActivity.class);
        openIntent.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        int pendingFlags = PendingIntent.FLAG_UPDATE_CURRENT;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            pendingFlags |= PendingIntent.FLAG_IMMUTABLE;
        }
        PendingIntent contentIntent = PendingIntent.getActivity(this, 0, openIntent, pendingFlags);

        PendingIntent prevPi = makeServiceActionIntent(ACTION_PREV, 11);
        PendingIntent togglePi = makeServiceActionIntent(ACTION_TOGGLE, 12);
        PendingIntent nextPi = makeServiceActionIntent(ACTION_NEXT, 13);

        NotificationCompat.Builder builder = new NotificationCompat.Builder(this, CHANNEL_ID)
                .setSmallIcon(R.drawable.ic_launcher_fg)
                .setContentTitle(curTitle)
                .setContentText(curArtist)
                .setSubText("自由音乐")
                .setContentIntent(contentIntent)
                .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
                .setOngoing(curPlaying)
                .setOnlyAlertOnce(true)
                .setShowWhen(false)
                .setSilent(true)
                .setCategory(NotificationCompat.CATEGORY_TRANSPORT)
                .setPriority(NotificationCompat.PRIORITY_LOW)
                .addAction(R.drawable.ic_media_prev, "上一首", prevPi)
                .addAction(
                        curPlaying ? R.drawable.ic_media_pause : R.drawable.ic_media_play,
                        curPlaying ? "暂停" : "播放",
                        togglePi
                )
                .addAction(R.drawable.ic_media_next, "下一首", nextPi)
                .setStyle(new androidx.media.app.NotificationCompat.MediaStyle()
                        .setMediaSession(mediaSession.getSessionToken())
                        .setShowActionsInCompactView(0, 1, 2));

        if (curCoverBitmap != null && !curCoverBitmap.isRecycled()) {
            builder.setLargeIcon(curCoverBitmap);
        }
        return builder.build();
    }

    private void postForegroundNotification() {
        Notification notification = buildMediaNotification();
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(NOTIF_ID, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK);
        } else {
            startForeground(NOTIF_ID, notification);
        }
    }

    private void updateNotificationOnly() {
        if (notificationManager != null) {
            notificationManager.notify(NOTIF_ID, buildMediaNotification());
        }
    }

    @Override
    public void onTaskRemoved(Intent rootIntent) {
        releaseResources();
        stopForeground(true);
        stopSelf();
        super.onTaskRemoved(rootIntent);
    }

    @Override
    public void onDestroy() {
        releaseResources();
        super.onDestroy();
    }

    private void releaseResources() {
        abandonFocus();
        if (noisyReceiverRegistered) {
            try {
                unregisterReceiver(noisyReceiver);
            } catch (Exception ignored) {
            }
            noisyReceiverRegistered = false;
        }
        if (wakeLock != null && wakeLock.isHeld()) {
            try {
                wakeLock.release();
            } catch (Exception ignored) {
            }
        }
        if (mediaSession != null) {
            try {
                mediaSession.setActive(false);
                mediaSession.release();
            } catch (Exception ignored) {
            }
            mediaSession = null;
        }
        artExecutor.shutdownNow();
    }

    private void createNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            NotificationChannel channel = new NotificationChannel(
                    CHANNEL_ID,
                    "自由音乐播控面板",
                    NotificationManager.IMPORTANCE_LOW
            );
            channel.setDescription("在下拉状态栏和锁屏界面显示音乐控制面板");
            channel.setShowBadge(false);
            channel.setLockscreenVisibility(Notification.VISIBILITY_PUBLIC);
            if (notificationManager != null) {
                notificationManager.createNotificationChannel(channel);
            }
        }
    }

    @Nullable
    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }
}
