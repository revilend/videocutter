package uz.revilend.aivideocutter;

import android.app.Activity;
import android.content.ContentValues;
import android.content.Intent;
import android.database.Cursor;
import android.media.MediaExtractor;
import android.media.MediaFormat;
import android.media.MediaMetadataRetriever;
import android.net.Uri;
import android.os.Build;
import android.os.Environment;
import android.os.ParcelFileDescriptor;
import android.provider.MediaStore;
import android.provider.OpenableColumns;

import androidx.activity.result.ActivityResult;

import com.arthenica.ffmpegkit.FFmpegKit;
import com.arthenica.ffmpegkit.FFmpegKitConfig;
import com.arthenica.ffmpegkit.FFmpegSession;
import com.arthenica.ffmpegkit.ReturnCode;
import com.getcapacitor.JSArray;
import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.ActivityCallback;
import com.getcapacitor.annotation.CapacitorPlugin;

import org.json.JSONObject;

import java.io.BufferedWriter;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.FileWriter;
import java.io.InputStream;
import java.io.OutputStream;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

@CapacitorPlugin(name = "VideoCutter")
public class VideoCutterPlugin extends Plugin {

    private final ExecutorService executor = Executors.newSingleThreadExecutor();
    private volatile String lastFfmpegError = "";

    private static class CutOptions {
        String mode = "smart";      // smart | reencode | audio_only
        String quality = "high";    // high | medium | compact
        boolean mute = false;
    }

    private static class CutPiece {
        final double startSec;
        final double endSec;
        final boolean streamCopy;

        CutPiece(double startSec, double endSec, boolean streamCopy) {
            this.startSec = startSec;
            this.endSec = endSec;
            this.streamCopy = streamCopy;
        }
    }

    private static class MediaMeta {
        String videoMime = "";
        boolean hasAudio = false;
        int audioSampleRate = 44100;
        int audioChannels = 2;
        int rotation = 0;
        double durationSec = 0.0;
        List<CutPiece> smartPieces = new ArrayList<>();
    }

    @PluginMethod
    public void pickVideo(PluginCall call) {
        Intent intent = new Intent(Intent.ACTION_OPEN_DOCUMENT);
        intent.addCategory(Intent.CATEGORY_OPENABLE);
        intent.setType("video/*");
        intent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION);
        startActivityForResult(call, intent, "onPickVideoResult");
    }

    @ActivityCallback
    private void onPickVideoResult(PluginCall call, ActivityResult result) {
        if (call == null) return;
        if (result.getResultCode() != Activity.RESULT_OK || result.getData() == null) {
            call.reject("Video tanlanmadi.");
            return;
        }
        Intent data = result.getData();
        Uri uri = data.getData();
        if (uri == null) {
            call.reject("Video manzili olinmadi.");
            return;
        }

        try {
            final int takeFlags = data.getFlags() & Intent.FLAG_GRANT_READ_URI_PERMISSION;
            if (takeFlags != 0) {
                getContext().getContentResolver().takePersistableUriPermission(uri, Intent.FLAG_GRANT_READ_URI_PERMISSION);
            }
        } catch (Exception ignored) {
        }

        String name = "video.mp4";
        long sizeBytes = 0L;
        try (Cursor cursor = getContext().getContentResolver().query(uri, null, null, null, null)) {
            if (cursor != null && cursor.moveToFirst()) {
                int nameIdx = cursor.getColumnIndex(OpenableColumns.DISPLAY_NAME);
                int sizeIdx = cursor.getColumnIndex(OpenableColumns.SIZE);
                if (nameIdx >= 0 && cursor.getString(nameIdx) != null) {
                    name = cursor.getString(nameIdx);
                }
                if (sizeIdx >= 0 && !cursor.isNull(sizeIdx)) {
                    sizeBytes = cursor.getLong(sizeIdx);
                }
            }
        } catch (Exception ignored) {
        }

        double durationSec = 0.0;
        MediaMetadataRetriever retriever = new MediaMetadataRetriever();
        try {
            retriever.setDataSource(getContext(), uri);
            String durMs = retriever.extractMetadata(MediaMetadataRetriever.METADATA_KEY_DURATION);
            if (durMs != null) {
                durationSec = Double.parseDouble(durMs) / 1000.0;
            }
        } catch (Exception e) {
            call.reject("Video uzunligini o'qib bo'lmadi: " + e.getMessage());
            return;
        } finally {
            try {
                retriever.release();
            } catch (Exception ignored) {
            }
        }

        if (durationSec <= 0.0) {
            call.reject("Videoning davomiyligi aniqlanmadi.");
            return;
        }

        JSObject res = new JSObject();
        res.put("uri", uri.toString());
        res.put("filename", name);
        res.put("sizeBytes", sizeBytes);
        res.put("duration", Math.round(durationSec * 1000.0) / 1000.0);
        call.resolve(res);
    }

    @PluginMethod
    public void cutVideo(PluginCall call) {
        String uriStr = call.getString("uri");
        String filename = call.getString("filename", "video.mp4");
        JSArray keepArr = call.getArray("keepRanges");

        CutOptions opts = new CutOptions();
        opts.mode = call.getString("mode", "smart");
        opts.quality = call.getString("quality", "high");
        opts.mute = Boolean.TRUE.equals(call.getBoolean("mute", false));

        if (uriStr == null || uriStr.isEmpty()) {
            call.reject("Video URI berilmadi.");
            return;
        }
        if (keepArr == null || keepArr.length() == 0) {
            call.reject("Saqlanadigan vaqt oraliqlari bo'sh.");
            return;
        }

        List<double[]> ranges = new ArrayList<>();
        try {
            for (int i = 0; i < keepArr.length(); i++) {
                JSONObject obj = keepArr.getJSONObject(i);
                double s = obj.getDouble("start");
                double e = obj.getDouble("end");
                if (e > s) {
                    ranges.add(new double[]{s, e});
                }
            }
        } catch (Exception e) {
            call.reject("Oraliqlar formati noto'g'ri.");
            return;
        }

        if (ranges.isEmpty()) {
            call.reject("Saqlanadigan qism qolmadi.");
            return;
        }

        executor.execute(() -> performCut(call, Uri.parse(uriStr), filename, ranges, opts));
    }

    private void emitProgress(int percent, String stage) {
        JSObject data = new JSObject();
        data.put("percent", Math.max(0, Math.min(100, percent)));
        data.put("stage", stage);
        notifyListeners("cutProgress", data);
    }

    private MediaMeta inspectMedia(Uri sourceUri, List<double[]> ranges, CutOptions opts) throws Exception {
        MediaMeta meta = new MediaMeta();
        MediaExtractor extractor = new MediaExtractor();
        ParcelFileDescriptor pfd = null;
        try {
            pfd = getContext().getContentResolver().openFileDescriptor(sourceUri, "r");
            if (pfd == null) {
                throw new Exception("Video faylni o'qib bo'lmadi.");
            }
            extractor.setDataSource(pfd.getFileDescriptor());

            int videoTrackIdx = -1;
            MediaFormat videoFmt = null;
            MediaFormat audioFmt = null;

            for (int i = 0; i < extractor.getTrackCount(); i++) {
                MediaFormat fmt = extractor.getTrackFormat(i);
                String mime = fmt.getString(MediaFormat.KEY_MIME);
                if (mime != null && mime.startsWith("video/") && videoTrackIdx == -1) {
                    videoTrackIdx = i;
                    videoFmt = fmt;
                    meta.videoMime = mime;
                } else if (mime != null && mime.startsWith("audio/") && !meta.hasAudio) {
                    meta.hasAudio = true;
                    audioFmt = fmt;
                }
            }

            if (videoTrackIdx == -1 || videoFmt == null) {
                throw new Exception("Faylda video oqimi topilmadi.");
            }

            if (videoFmt.containsKey(MediaFormat.KEY_DURATION)) {
                meta.durationSec = videoFmt.getLong(MediaFormat.KEY_DURATION) / 1_000_000.0;
            }
            if (videoFmt.containsKey(MediaFormat.KEY_ROTATION)) {
                meta.rotation = videoFmt.getInteger(MediaFormat.KEY_ROTATION);
            }
            if (audioFmt != null) {
                if (audioFmt.containsKey(MediaFormat.KEY_SAMPLE_RATE)) {
                    meta.audioSampleRate = audioFmt.getInteger(MediaFormat.KEY_SAMPLE_RATE);
                }
                if (audioFmt.containsKey(MediaFormat.KEY_CHANNEL_COUNT)) {
                    meta.audioChannels = audioFmt.getInteger(MediaFormat.KEY_CHANNEL_COUNT);
                }
            }

            boolean allowSmart = "smart".equals(opts.mode)
                    && "high".equals(opts.quality)
                    && !opts.mute
                    && ("video/avc".equalsIgnoreCase(meta.videoMime)
                    || "video/hevc".equalsIgnoreCase(meta.videoMime))
                    && meta.rotation == 0;

            if (allowSmart) {
                extractor.selectTrack(videoTrackIdx);
                for (double[] r : ranges) {
                    double segStart = r[0];
                    double segEnd = r[1];
                    double segLen = segEnd - segStart;

                    if (segLen < 2.5) {
                        meta.smartPieces.add(new CutPiece(segStart, segEnd, false));
                        continue;
                    }

                    double kStartSec;
                    if (segStart <= 0.05) {
                        kStartSec = 0.0;
                    } else {
                        long startUs = (long) (segStart * 1_000_000.0);
                        extractor.seekTo(startUs, MediaExtractor.SEEK_TO_NEXT_SYNC);
                        long kUs = extractor.getSampleTime();
                        kStartSec = kUs > startUs ? (kUs / 1_000_000.0) : segEnd;
                    }

                    boolean toEndOfVideo = meta.durationSec > 0 && segEnd >= (meta.durationSec - 0.15);
                    double kEndSec;
                    if (toEndOfVideo) {
                        kEndSec = segEnd;
                    } else {
                        long endUs = (long) (segEnd * 1_000_000.0);
                        extractor.seekTo(endUs, MediaExtractor.SEEK_TO_PREVIOUS_SYNC);
                        long kUs = extractor.getSampleTime();
                        kEndSec = (kUs > 0 && kUs <= endUs) ? (kUs / 1_000_000.0) : segStart;
                    }

                    if (kEndSec - kStartSec < 2.0) {
                        meta.smartPieces.add(new CutPiece(segStart, segEnd, false));
                    } else {
                        if (kStartSec - segStart > 0.04) {
                            meta.smartPieces.add(new CutPiece(segStart, kStartSec, false));
                        }
                        meta.smartPieces.add(new CutPiece(kStartSec, kEndSec, true));
                        if (!toEndOfVideo && (segEnd - kEndSec > 0.04)) {
                            meta.smartPieces.add(new CutPiece(kEndSec, segEnd, false));
                        }
                    }
                }
            } else {
                for (double[] r : ranges) {
                    meta.smartPieces.add(new CutPiece(r[0], r[1], false));
                }
            }
        } finally {
            try { extractor.release(); } catch (Exception ignored) {}
            try { if (pfd != null) pfd.close(); } catch (Exception ignored) {}
        }
        return meta;
    }

    private void performCut(PluginCall call, Uri sourceUri, String originalName, List<double[]> ranges, CutOptions opts) {
        File cacheDir = null;
        File tempOut = null;
        lastFfmpegError = "";

        try {
            emitProgress(4, "Kino tahlil qilinmoqda…");
            MediaMeta meta = inspectMedia(sourceUri, ranges, opts);

            if ("audio_only".equals(opts.mode) && !meta.hasAudio) {
                call.reject("Bu videoda ovoz oqimi topilmadi.");
                return;
            }

            String baseStem = originalName.replaceAll("\\.[^.]+$", "").replaceAll("[^A-Za-z0-9._-]+", "_");
            if (baseStem.isEmpty()) baseStem = "video";
            if (baseStem.length() > 60) baseStem = baseStem.substring(0, 60);

            boolean audioOnly = "audio_only".equals(opts.mode);
            String ext = audioOnly ? ".m4a" : ".mp4";
            String mimeType = audioOnly ? "audio/mp4" : "video/mp4";
            String outFileName = baseStem + (audioOnly ? "_audio_" : "_cut_") + System.currentTimeMillis() + ext;

            File baseCache = getContext().getExternalCacheDir();
            if (baseCache == null) baseCache = getContext().getCacheDir();
            cacheDir = new File(baseCache, "cuts");
            if (!cacheDir.exists()) cacheDir.mkdirs();
            cleanupDir(cacheDir);

            tempOut = new File(cacheDir, outFileName);

            double totalKeepSec = 0.0;
            for (double[] r : ranges) totalKeepSec += (r[1] - r[0]);
            if (totalKeepSec <= 0.0) totalKeepSec = 1.0;

            boolean ok;
            if (audioOnly) {
                ok = runAudioOnlyPipeline(sourceUri, meta, ranges, cacheDir, tempOut, totalKeepSec);
            } else {
                ok = runPiecesPipeline(sourceUri, meta, meta.smartPieces, cacheDir, tempOut, totalKeepSec, opts);
                if (!ok && "smart".equals(opts.mode)) {
                    cleanupPartsOnly(cacheDir, tempOut);
                    List<CutPiece> fallbackPieces = new ArrayList<>();
                    for (double[] r : ranges) {
                        fallbackPieces.add(new CutPiece(r[0], r[1], false));
                    }
                    ok = runPiecesPipeline(sourceUri, meta, fallbackPieces, cacheDir, tempOut, totalKeepSec, opts);
                }
            }

            if (!ok) {
                String tailErr = lastFfmpegError.isEmpty() ? "" : ("\n" + lastFfmpegError);
                call.reject("FFmpeg bilan kesishda xatolik yuz berdi." + tailErr);
                return;
            }

            emitProgress(95, "Downloads papkasiga saqlanmoqda…");
            String savedUriStr = saveToDownloads(tempOut, outFileName, mimeType);
            long outSize = tempOut.length();

            emitProgress(100, "Tayyor!");
            JSObject res = new JSObject();
            res.put("savedUri", savedUriStr);
            res.put("filename", outFileName);
            res.put("sizeBytes", outSize);
            res.put("outputDuration", Math.round(totalKeepSec * 1000.0) / 1000.0);
            call.resolve(res);
        } catch (Throwable t) {
            call.reject("Telefonda kesishda xatolik: " + t.getClass().getSimpleName() + ": " + t.getMessage());
        } finally {
            FFmpegKitConfig.enableStatisticsCallback(null);
            if (cacheDir != null) {
                cleanupDir(cacheDir);
            }
        }
    }

    private void captureSessionError(FFmpegSession session) {
        if (session == null) return;
        String logs = session.getAllLogsAsString();
        if (logs == null || logs.trim().isEmpty()) return;
        String[] lines = logs.trim().split("\\r?\\n");
        int start = Math.max(0, lines.length - 3);
        StringBuilder sb = new StringBuilder();
        for (int i = start; i < lines.length; i++) {
            if (sb.length() > 0) sb.append(" | ");
            sb.append(lines[i].trim());
        }
        lastFfmpegError = sb.toString();
    }

    private boolean runAudioOnlyPipeline(
            Uri sourceUri,
            MediaMeta meta,
            List<double[]> ranges,
            File cacheDir,
            File tempOut,
            double totalKeepSec
    ) throws Exception {
        List<File> partFiles = new ArrayList<>();
        final double[] doneSec = {0.0};
        final int[] lastPct = {8};

        for (int i = 0; i < ranges.size(); i++) {
            double[] r = ranges.get(i);
            double pieceDur = Math.max(0.05, r[1] - r[0]);
            File partFile = new File(cacheDir, "audio_" + i + ".aac");
            partFiles.add(partFile);

            final int idx = i;
            final double baseDone = doneSec[0];
            FFmpegKitConfig.enableStatisticsCallback(stats -> {
                if (stats == null) return;
                double curSec = Math.max(0.0, stats.getTime() / 1000.0);
                double frac = Math.min(1.0, (baseDone + Math.min(pieceDur, curSec)) / totalKeepSec);
                int pct = 8 + (int) (frac * 80.0);
                if (pct > lastPct[0]) {
                    lastPct[0] = pct;
                    emitProgress(pct, "Audio ajratilmoqda… (" + (idx + 1) + "/" + ranges.size() + ")");
                }
            });

            String safIn = FFmpegKitConfig.getSafParameterForRead(getContext(), sourceUri);
            String[] cmd = new String[]{
                    "-ss", String.format(Locale.US, "%.3f", r[0]),
                    "-i", safIn,
                    "-t", String.format(Locale.US, "%.3f", pieceDur),
                    "-vn",
                    "-c:a", "aac",
                    "-ar", String.valueOf(meta.audioSampleRate),
                    "-ac", String.valueOf(meta.audioChannels),
                    "-b:a", "192k",
                    "-f", "adts",
                    "-y", partFile.getAbsolutePath()
            };

            FFmpegSession session = FFmpegKit.executeWithArguments(cmd);
            if (!ReturnCode.isSuccess(session.getReturnCode()) || !partFile.exists() || partFile.length() == 0) {
                captureSessionError(session);
                return false;
            }
            doneSec[0] += pieceDur;
        }

        emitProgress(90, "Audio birlashtirilmoqda…");
        FFmpegKitConfig.enableStatisticsCallback(null);

        File listFile = new File(cacheDir, "audio_concat.txt");
        try (BufferedWriter bw = new BufferedWriter(new FileWriter(listFile))) {
            for (File pf : partFiles) {
                bw.write("file '" + pf.getAbsolutePath().replace("'", "'\\''") + "'");
                bw.newLine();
            }
        }

        FFmpegSession mergeSession = FFmpegKit.executeWithArguments(new String[]{
                "-f", "concat",
                "-safe", "0",
                "-i", listFile.getAbsolutePath(),
                "-c", "copy",
                "-bsf:a", "aac_adtstoasc",
                "-movflags", "+faststart",
                "-y", tempOut.getAbsolutePath()
        });
        if (!ReturnCode.isSuccess(mergeSession.getReturnCode()) || !tempOut.exists() || tempOut.length() == 0) {
            captureSessionError(mergeSession);
            return false;
        }
        return true;
    }

    private boolean runPiecesPipeline(
            Uri sourceUri,
            MediaMeta meta,
            List<CutPiece> pieces,
            File cacheDir,
            File tempOut,
            double totalKeepSec,
            CutOptions opts
    ) throws Exception {
        List<File> partFiles = new ArrayList<>();
        final double[] doneSec = {0.0};
        final int[] lastPct = {8};

        boolean isHevc = "video/hevc".equalsIgnoreCase(meta.videoMime);
        String vEnc = isHevc ? "libx265" : "libx264";
        String bsfVideo = isHevc ? "hevc_mp4toannexb" : "h264_mp4toannexb";
        String crf = "compact".equals(opts.quality) ? "28" : ("medium".equals(opts.quality) ? "24" : "18");
        boolean keepAudio = meta.hasAudio && !opts.mute;

        for (int i = 0; i < pieces.size(); i++) {
            CutPiece p = pieces.get(i);
            double pieceDur = Math.max(0.05, p.endSec - p.startSec);
            File partFile = new File(cacheDir, "part_" + i + ".ts");
            partFiles.add(partFile);

            final int pieceIdx = i;
            final double baseDone = doneSec[0];
            FFmpegKitConfig.enableStatisticsCallback(stats -> {
                if (stats == null) return;
                double curSec = Math.max(0.0, stats.getTime() / 1000.0);
                double frac = Math.min(1.0, (baseDone + Math.min(pieceDur, curSec)) / totalKeepSec);
                int pct = 8 + (int) (frac * 80.0);
                if (pct > lastPct[0]) {
                    lastPct[0] = pct;
                    emitProgress(pct, p.streamCopy
                            ? "Asosiy qism ko'chirilmoqda… (" + (pieceIdx + 1) + "/" + pieces.size() + ")"
                            : "Aniq kadr kesilmoqda… (" + (pieceIdx + 1) + "/" + pieces.size() + ")");
                }
            });

            String safIn = FFmpegKitConfig.getSafParameterForRead(getContext(), sourceUri);
            List<String> cmd = new ArrayList<>();

            if (p.streamCopy) {
                double seekSec = p.startSec > 0.05 ? (p.startSec + 0.002) : 0.0;
                cmd.add("-ss");
                cmd.add(String.format(Locale.US, "%.3f", seekSec));
                cmd.add("-i");
                cmd.add(safIn);
                cmd.add("-t");
                cmd.add(String.format(Locale.US, "%.3f", pieceDur));
                cmd.add("-map");
                cmd.add("0:v:0");
                if (keepAudio) {
                    cmd.add("-map");
                    cmd.add("0:a:0");
                }
                cmd.add("-c");
                cmd.add("copy");
                cmd.add("-bsf:v");
                cmd.add(bsfVideo);
                cmd.add("-avoid_negative_ts");
                cmd.add("make_zero");
                cmd.add("-f");
                cmd.add("mpegts");
                cmd.add("-y");
                cmd.add(partFile.getAbsolutePath());
            } else {
                cmd.add("-ss");
                cmd.add(String.format(Locale.US, "%.3f", p.startSec));
                cmd.add("-i");
                cmd.add(safIn);
                cmd.add("-t");
                cmd.add(String.format(Locale.US, "%.3f", pieceDur));
                cmd.add("-map");
                cmd.add("0:v:0");
                if (keepAudio) {
                    cmd.add("-map");
                    cmd.add("0:a:0");
                } else {
                    cmd.add("-an");
                }
                if ("compact".equals(opts.quality)) {
                    cmd.add("-vf");
                    cmd.add("scale=-2:'min(720,ih)'");
                }
                cmd.add("-c:v");
                cmd.add(vEnc);
                cmd.add("-preset");
                cmd.add("ultrafast");
                cmd.add("-crf");
                cmd.add(crf);
                cmd.add("-pix_fmt");
                cmd.add("yuv420p");
                if (keepAudio) {
                    cmd.add("-c:a");
                    cmd.add("aac");
                    cmd.add("-ar");
                    cmd.add(String.valueOf(meta.audioSampleRate));
                    cmd.add("-ac");
                    cmd.add(String.valueOf(meta.audioChannels));
                    cmd.add("-b:a");
                    cmd.add("compact".equals(opts.quality) ? "96k" : "128k");
                }
                cmd.add("-f");
                cmd.add("mpegts");
                cmd.add("-y");
                cmd.add(partFile.getAbsolutePath());
            }

            FFmpegSession session = FFmpegKit.executeWithArguments(cmd.toArray(new String[0]));
            if (!ReturnCode.isSuccess(session.getReturnCode()) || !partFile.exists() || partFile.length() == 0) {
                captureSessionError(session);
                return false;
            }
            doneSec[0] += pieceDur;
        }

        emitProgress(90, "Qismlar birlashtirilmoqda…");
        FFmpegKitConfig.enableStatisticsCallback(null);

        File listFile = new File(cacheDir, "concat_list.txt");
        try (BufferedWriter bw = new BufferedWriter(new FileWriter(listFile))) {
            for (File pf : partFiles) {
                String escaped = pf.getAbsolutePath().replace("'", "'\\''");
                bw.write("file '" + escaped + "'");
                bw.newLine();
            }
        }

        List<String> mergeCmd = new ArrayList<>();
        mergeCmd.add("-f");
        mergeCmd.add("concat");
        mergeCmd.add("-safe");
        mergeCmd.add("0");
        mergeCmd.add("-i");
        mergeCmd.add(listFile.getAbsolutePath());
        mergeCmd.add("-c");
        mergeCmd.add("copy");
        if (keepAudio) {
            mergeCmd.add("-bsf:a");
            mergeCmd.add("aac_adtstoasc");
        }
        mergeCmd.add("-movflags");
        mergeCmd.add("+faststart");
        mergeCmd.add("-y");
        mergeCmd.add(tempOut.getAbsolutePath());

        FFmpegSession mergeSession = FFmpegKit.executeWithArguments(mergeCmd.toArray(new String[0]));
        if (!ReturnCode.isSuccess(mergeSession.getReturnCode()) || !tempOut.exists() || tempOut.length() == 0) {
            captureSessionError(mergeSession);
            return false;
        }
        return true;
    }

    private void cleanupPartsOnly(File dir, File keepOut) {
        File[] files = dir.listFiles();
        if (files == null) return;
        for (File f : files) {
            if (keepOut != null && f.equals(keepOut)) continue;
            f.delete();
        }
    }

    private void cleanupDir(File dir) {
        File[] files = dir.listFiles();
        if (files == null) return;
        for (File f : files) {
            f.delete();
        }
    }

    private String saveToDownloads(File sourceFile, String displayName, String mimeType) throws Exception {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            ContentValues values = new ContentValues();
            values.put(MediaStore.Downloads.DISPLAY_NAME, displayName);
            values.put(MediaStore.Downloads.MIME_TYPE, mimeType);
            values.put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS + "/AIVideoCutter");
            values.put(MediaStore.Downloads.IS_PENDING, 1);

            Uri itemUri = getContext().getContentResolver().insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values);
            if (itemUri == null) {
                throw new Exception("Downloads papkasiga yozib bo'lmadi.");
            }
            try (InputStream in = new FileInputStream(sourceFile);
                 OutputStream out = getContext().getContentResolver().openOutputStream(itemUri)) {
                if (out == null) throw new Exception("Output stream ochilmadi.");
                byte[] buf = new byte[65536];
                int len;
                while ((len = in.read(buf)) > 0) {
                    out.write(buf, 0, len);
                }
            }
            values.clear();
            values.put(MediaStore.Downloads.IS_PENDING, 0);
            getContext().getContentResolver().update(itemUri, values, null, null);
            return itemUri.toString();
        } else {
            File dlDir = new File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS), "AIVideoCutter");
            if (!dlDir.exists()) dlDir.mkdirs();
            File dst = new File(dlDir, displayName);
            try (InputStream in = new FileInputStream(sourceFile);
                 OutputStream out = new FileOutputStream(dst)) {
                byte[] buf = new byte[65536];
                int len;
                while ((len = in.read(buf)) > 0) {
                    out.write(buf, 0, len);
                }
            }
            return Uri.fromFile(dst).toString();
        }
    }
}
