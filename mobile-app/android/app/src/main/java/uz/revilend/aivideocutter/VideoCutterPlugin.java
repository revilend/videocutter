package uz.revilend.aivideocutter;

import android.app.Activity;
import android.content.ContentValues;
import android.content.Intent;
import android.database.Cursor;
import android.media.MediaCodec;
import android.media.MediaExtractor;
import android.media.MediaFormat;
import android.media.MediaMetadataRetriever;
import android.media.MediaMuxer;
import android.net.Uri;
import android.os.Build;
import android.os.Environment;
import android.os.ParcelFileDescriptor;
import android.provider.MediaStore;
import android.provider.OpenableColumns;

import androidx.activity.result.ActivityResult;

import com.getcapacitor.JSArray;
import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.ActivityCallback;
import com.getcapacitor.annotation.CapacitorPlugin;

import org.json.JSONObject;

import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.ByteBuffer;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

@CapacitorPlugin(name = "VideoCutter")
public class VideoCutterPlugin extends Plugin {

    private final ExecutorService executor = Executors.newSingleThreadExecutor();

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

        executor.execute(() -> performCut(call, Uri.parse(uriStr), filename, ranges));
    }

    private void emitProgress(int percent, String stage) {
        JSObject data = new JSObject();
        data.put("percent", Math.max(0, Math.min(100, percent)));
        data.put("stage", stage);
        notifyListeners("cutProgress", data);
    }

    private void performCut(PluginCall call, Uri sourceUri, String originalName, List<double[]> ranges) {
        MediaExtractor videoExtractor = new MediaExtractor();
        MediaExtractor audioExtractor = new MediaExtractor();
        MediaMuxer muxer = null;
        ParcelFileDescriptor pfdVideo = null;
        ParcelFileDescriptor pfdAudio = null;
        File tempOut = null;

        try {
            emitProgress(5, "Kino ochilmoqda…");
            pfdVideo = getContext().getContentResolver().openFileDescriptor(sourceUri, "r");
            pfdAudio = getContext().getContentResolver().openFileDescriptor(sourceUri, "r");
            if (pfdVideo == null || pfdAudio == null) {
                call.reject("Video faylni o'qib bo'lmadi.");
                return;
            }

            videoExtractor.setDataSource(pfdVideo.getFileDescriptor());
            audioExtractor.setDataSource(pfdAudio.getFileDescriptor());

            int videoTrackIdx = -1;
            int audioTrackIdx = -1;
            MediaFormat videoFormat = null;
            MediaFormat audioFormat = null;

            for (int i = 0; i < videoExtractor.getTrackCount(); i++) {
                MediaFormat fmt = videoExtractor.getTrackFormat(i);
                String mime = fmt.getString(MediaFormat.KEY_MIME);
                if (mime != null && mime.startsWith("video/") && videoTrackIdx == -1) {
                    videoTrackIdx = i;
                    videoFormat = fmt;
                } else if (mime != null && mime.startsWith("audio/") && audioTrackIdx == -1) {
                    audioTrackIdx = i;
                    audioFormat = fmt;
                }
            }

            if (videoTrackIdx == -1 || videoFormat == null) {
                call.reject("Faylda video oqimi topilmadi.");
                return;
            }

            videoExtractor.selectTrack(videoTrackIdx);
            if (audioTrackIdx >= 0) {
                audioExtractor.selectTrack(audioTrackIdx);
            }

            String baseStem = originalName.replaceAll("\\.[^.]+$", "").replaceAll("[^A-Za-z0-9._-]+", "_");
            if (baseStem.isEmpty()) baseStem = "video";
            if (baseStem.length() > 60) baseStem = baseStem.substring(0, 60);
            String outFileName = baseStem + "_cut_" + System.currentTimeMillis() + ".mp4";

            File baseCache = getContext().getExternalCacheDir();
            if (baseCache == null) baseCache = getContext().getCacheDir();
            File cacheDir = new File(baseCache, "cuts");
            if (!cacheDir.exists()) cacheDir.mkdirs();
            // Eski qolib ketgan vaqtinchalik fayllarni tozalash
            File[] oldFiles = cacheDir.listFiles();
            if (oldFiles != null) {
                for (File f : oldFiles) {
                    f.delete();
                }
            }
            tempOut = new File(cacheDir, outFileName);

            muxer = new MediaMuxer(tempOut.getAbsolutePath(), MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4);
            int muxVideoTrack = muxer.addTrack(videoFormat);
            int muxAudioTrack = -1;
            boolean hasAudio = false;
            if (audioTrackIdx >= 0 && audioFormat != null) {
                try {
                    muxAudioTrack = muxer.addTrack(audioFormat);
                    hasAudio = true;
                } catch (Exception ignored) {
                    hasAudio = false;
                }
            }

            if (videoFormat.containsKey(MediaFormat.KEY_ROTATION)) {
                muxer.setOrientationHint(videoFormat.getInteger(MediaFormat.KEY_ROTATION));
            }

            muxer.start();

            double totalKeepSec = 0.0;
            for (double[] r : ranges) totalKeepSec += (r[1] - r[0]);
            if (totalKeepSec <= 0.0) totalKeepSec = 1.0;

            int bufferSize = 4 * 1024 * 1024;
            if (videoFormat.containsKey(MediaFormat.KEY_MAX_INPUT_SIZE)) {
                bufferSize = Math.max(bufferSize, videoFormat.getInteger(MediaFormat.KEY_MAX_INPUT_SIZE));
            }
            ByteBuffer buffer = ByteBuffer.allocate(bufferSize);
            MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();

            long videoPtsOffsetUs = 0L;
            long audioPtsOffsetUs = 0L;
            long lastVideoPtsUs = -1L;
            long lastAudioPtsUs = -1L;
            double doneSec = 0.0;
            int lastReportedPct = 5;

            for (int segIdx = 0; segIdx < ranges.size(); segIdx++) {
                double[] seg = ranges.get(segIdx);
                long startUs = (long) (seg[0] * 1_000_000.0);
                long endUs = (long) (seg[1] * 1_000_000.0);

                videoExtractor.seekTo(startUs, MediaExtractor.SEEK_TO_PREVIOUS_SYNC);
                long firstVideoSampleUs = -1L;
                long maxSegVideoPtsUs = videoPtsOffsetUs;

                while (true) {
                    buffer.clear();
                    int sampleSize = videoExtractor.readSampleData(buffer, 0);
                    if (sampleSize < 0) break;

                    long sampleTimeUs = videoExtractor.getSampleTime();
                    if (sampleTimeUs < 0) break;
                    if (firstVideoSampleUs < 0) {
                        firstVideoSampleUs = sampleTimeUs;
                    }
                    if (sampleTimeUs > endUs) break;

                    long deltaUs = Math.max(0L, sampleTimeUs - firstVideoSampleUs);
                    long outPtsUs = videoPtsOffsetUs + deltaUs;
                    // B-frame'lar sababli PTS orqaga qaytmasligi uchun qat'iy o'suvchi tartib
                    if (outPtsUs <= lastVideoPtsUs) {
                        outPtsUs = lastVideoPtsUs + 1000L;
                    }
                    lastVideoPtsUs = outPtsUs;
                    if (outPtsUs > maxSegVideoPtsUs) {
                        maxSegVideoPtsUs = outPtsUs;
                    }

                    buffer.position(0);
                    buffer.limit(sampleSize);
                    info.offset = 0;
                    info.size = sampleSize;
                    info.presentationTimeUs = outPtsUs;
                    info.flags = mapSampleFlags(videoExtractor.getSampleFlags());
                    muxer.writeSampleData(muxVideoTrack, buffer, info);
                    videoExtractor.advance();

                    int pct = 10 + (int) (((doneSec + (deltaUs / 1_000_000.0)) / totalKeepSec) * 80.0);
                    if (pct > lastReportedPct + 2) {
                        lastReportedPct = pct;
                        emitProgress(pct, "Telefonda kesilmoqda… (" + (segIdx + 1) + "/" + ranges.size() + ")");
                    }
                }

                long nextOffsetUs = Math.max(videoPtsOffsetUs + 33_333L, maxSegVideoPtsUs + 33_333L);

                if (hasAudio && firstVideoSampleUs >= 0) {
                    audioExtractor.seekTo(firstVideoSampleUs, MediaExtractor.SEEK_TO_CLOSEST_SYNC);
                    long firstAudioSampleUs = -1L;
                    while (true) {
                        buffer.clear();
                        int sampleSize = audioExtractor.readSampleData(buffer, 0);
                        if (sampleSize < 0) break;

                        long sampleTimeUs = audioExtractor.getSampleTime();
                        if (sampleTimeUs < 0) break;
                        if (firstAudioSampleUs < 0) {
                            firstAudioSampleUs = sampleTimeUs;
                        }
                        if (sampleTimeUs > endUs) break;

                        long deltaUs = Math.max(0L, sampleTimeUs - firstAudioSampleUs);
                        long outAudioPtsUs = audioPtsOffsetUs + deltaUs;
                        if (outAudioPtsUs <= lastAudioPtsUs) {
                            outAudioPtsUs = lastAudioPtsUs + 1000L;
                        }
                        lastAudioPtsUs = outAudioPtsUs;

                        buffer.position(0);
                        buffer.limit(sampleSize);
                        info.offset = 0;
                        info.size = sampleSize;
                        info.presentationTimeUs = outAudioPtsUs;
                        info.flags = mapSampleFlags(audioExtractor.getSampleFlags());
                        muxer.writeSampleData(muxAudioTrack, buffer, info);
                        audioExtractor.advance();
                    }
                }

                videoPtsOffsetUs = nextOffsetUs;
                audioPtsOffsetUs = Math.max(nextOffsetUs, lastAudioPtsUs + 21_333L);
                doneSec += (seg[1] - seg[0]);
            }

            emitProgress(94, "Downloads papkasiga saqlanmoqda…");
            muxer.stop();
            muxer.release();
            muxer = null;

            String savedUriStr = saveToDownloads(tempOut, outFileName);
            long outSize = tempOut.length();
            double outDuration = videoPtsOffsetUs / 1_000_000.0;
            tempOut.delete();

            emitProgress(100, "Tayyor!");
            JSObject res = new JSObject();
            res.put("savedUri", savedUriStr);
            res.put("filename", outFileName);
            res.put("sizeBytes", outSize);
            res.put("outputDuration", Math.round(outDuration * 1000.0) / 1000.0);
            call.resolve(res);
        } catch (Exception e) {
            call.reject("Telefonda kesishda xatolik: " + e.getMessage());
        } finally {
            try { if (muxer != null) { muxer.stop(); muxer.release(); } } catch (Exception ignored) {}
            try { videoExtractor.release(); } catch (Exception ignored) {}
            try { audioExtractor.release(); } catch (Exception ignored) {}
            try { if (pfdVideo != null) pfdVideo.close(); } catch (Exception ignored) {}
            try { if (pfdAudio != null) pfdAudio.close(); } catch (Exception ignored) {}
            if (tempOut != null && tempOut.exists()) {
                tempOut.delete();
            }
        }
    }

    private int mapSampleFlags(int extractorFlags) {
        int flags = 0;
        if ((extractorFlags & MediaExtractor.SAMPLE_FLAG_SYNC) != 0) {
            flags |= MediaCodec.BUFFER_FLAG_KEY_FRAME;
        }
        return flags;
    }

    private String saveToDownloads(File sourceFile, String displayName) throws Exception {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            ContentValues values = new ContentValues();
            values.put(MediaStore.Downloads.DISPLAY_NAME, displayName);
            values.put(MediaStore.Downloads.MIME_TYPE, "video/mp4");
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
