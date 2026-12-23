package com.yu.phonefs;

import android.app.Activity;
import android.Manifest;
import android.content.Context;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Matrix;
import android.media.ExifInterface;
import android.content.pm.PackageManager;
import android.net.nsd.NsdManager;
import android.net.nsd.NsdServiceInfo;
import android.net.wifi.p2p.WifiP2pManager;
import android.net.wifi.p2p.WifiP2pGroup;
import android.net.wifi.p2p.WifiP2pConfig;
import android.net.wifi.p2p.WifiP2pDevice;
import android.net.wifi.p2p.WifiP2pDeviceList;
import android.net.wifi.WpsInfo;
import android.net.wifi.WifiManager;
import android.net.wifi.WifiConfiguration;
import android.os.Handler;
import android.os.Looper;
import android.os.Bundle;
import android.os.PowerManager;
import android.os.StatFs;
import android.util.Log;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;

import ai.onnxruntime.OnnxTensor;
import ai.onnxruntime.OrtEnvironment;
import ai.onnxruntime.OrtSession;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.FloatBuffer;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.ServerSocket;
import java.net.Socket;
import java.security.MessageDigest;

/** phonefs APK v0.1 — 手机端 HTTP chunk server（跟 D:\work\phonefs\phonefs.py 配套）。
 *
 *  端点（HTTP/1.0，Connection: close）:
 *    GET  /ping             -> "pong"
 *    GET  /stat             -> JSON {root, free, chunks}
 *    GET  /list             -> chunk id 每行一个
 *    GET  /chunk/<sha256>   -> bytes
 *    PUT  /chunk/<sha256>   -> body 存为 chunk（校验 sha256）
 *    DELETE /chunk/<sha256> -> 删除
 *
 *  USB 走 adb reverse tcp:8788 tcp:8788；WiFi 直接 http://<phone-ip>:8788
 *  存储根: getExternalFilesDir(null)/chunks = /sdcard/Android/data/com.yu.phonefs/files/chunks
 */
public class MainActivity extends Activity {
    private volatile Server server;
    private TextView tv;
    private WifiManager.WifiLock wifiLock;
    private PowerManager.WakeLock wakeLock;
    private WifiP2pManager p2p;
    private WifiP2pManager.Channel p2pChannel;
    private NsdManager nsdManager;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        LinearLayout ll = new LinearLayout(this);
        ll.setOrientation(LinearLayout.VERTICAL);
        int pad = (int) (16 * getResources().getDisplayMetrics().density);
        ll.setPadding(pad, pad * 3, pad, pad);
        tv = new TextView(this);
        tv.setTextSize(16);
        Button on = new Button(this); on.setText("启动服务（8788 端口）");
        Button off = new Button(this); off.setText("停止服务");
        on.setOnClickListener(v -> start());
        off.setOnClickListener(v -> stop());
        ll.addView(tv); ll.addView(on); ll.addView(off);
        setContentView(ll);
        if (checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) != PackageManager.PERMISSION_GRANTED)
            requestPermissions(new String[]{Manifest.permission.ACCESS_FINE_LOCATION}, 7);
        tv.setText("已停止\n存储目录：" + root().getAbsolutePath());
        start();   // 自动起 server（省得点按钮）
    }

    private File root() { return new File(getExternalFilesDir(null), "chunks"); }

    private void start() {
        if (server != null) return;
        File r = root();
        r.mkdirs();
        try {
            server = new Server(8788, r);
            server.start();
            new UdpEcho(8789).start();
            if (checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED && lohWanted()) startLocalOnlyHotspot();
            if (checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED && new File(getExternalFilesDir(null), "p2p.flag").exists()) startP2p();
            p2pCmd();
            registerNsd();
            try {
                WifiManager wm = (WifiManager) getApplicationContext().getSystemService(Context.WIFI_SERVICE);
                wifiLock = wm.createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "phonefs");
                wifiLock.setReferenceCounted(false);
                wifiLock.acquire();
                PowerManager pm = (PowerManager) getSystemService(Context.POWER_SERVICE);
                wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "phonefs");
                wakeLock.setReferenceCounted(false);
                wakeLock.acquire();
            } catch (Exception e) { Log.e("phonefs", "locks", e); }
            tv.setText("运行中 · 端口 8788\n存储目录：" + r.getAbsolutePath()
                    + "\n剩余空间 " + (freeBytes(r) / 1048576) + " MB");
        } catch (Exception e) {
            tv.setText("启动失败：" + e);
        }
    }

    private void stop() {
        if (server != null) { server.stopServer(); server = null; tv.setText("已停止"); }
        try { if (wifiLock != null && wifiLock.isHeld()) wifiLock.release(); } catch (Exception e) { }
        try { if (wakeLock != null && wakeLock.isHeld()) wakeLock.release(); } catch (Exception e) { }
    }

    @Override
    protected void onDestroy() {
        super.onDestroy();
        stop();
    }

    static long freeBytes(File r) {
        try {
            StatFs s = new StatFs(r.getAbsolutePath());
            return s.getAvailableBlocksLong() * s.getBlockSizeLong();
        } catch (Exception e) { return 0; }
    }

    private boolean lohWanted() {
        try { return new File(getExternalFilesDir(null), "loh.flag").exists(); } catch (Exception e) { return false; }
    }

    // ------------------------------------------------- WiFi Direct: cmd-file driven discover/connect
    private void ensureP2p() {
        if (p2p == null) {
            p2p = (WifiP2pManager) getSystemService(Context.WIFI_P2P_SERVICE);
            p2pChannel = p2p.initialize(this, getMainLooper(), null);
        }
    }

    private void writeFile(String name, String s) {
        try {
            File f = new File(getExternalFilesDir(null), name);
            FileOutputStream fo = new FileOutputStream(f);
            fo.write(s.getBytes("UTF-8")); fo.close();
        } catch (Exception e) { }
    }

    private String readCmd() {
        try {
            File f = new File(getExternalFilesDir(null), "p2p.cmd");
            if (!f.exists()) return "";
            FileInputStream fi = new FileInputStream(f);
            ByteArrayOutputStream bo = new ByteArrayOutputStream();
            byte[] b = new byte[256]; int n;
            while ((n = fi.read(b)) > 0) bo.write(b, 0, n);
            fi.close();
            return new String(bo.toByteArray(), "UTF-8").trim();
        } catch (Exception e) { return ""; }
    }

    private void p2pCmd() {
        try {
            String c = readCmd();
            if (c.length() == 0) return;
            Log.i("phonefs", "p2pCmd: " + c);
            ensureP2p();
            if (c.startsWith("discover")) {
                p2p.removeGroup(p2pChannel, null);
                p2p.discoverPeers(p2pChannel, new WifiP2pManager.ActionListener() {
                    public void onSuccess() { Log.i("phonefs", "discoverPeers started"); }
                    public void onFailure(int reason) { Log.e("phonefs", "discoverPeers fail " + reason); }
                });
                new Handler(Looper.getMainLooper()).postDelayed(new Runnable() { public void run() { requestPeers(); } }, 3000);
                new Handler(Looper.getMainLooper()).postDelayed(new Runnable() { public void run() { requestPeers(); } }, 7000);
            } else if (c.startsWith("connect ")) {
                String addr = c.substring(8).trim();
                WifiP2pConfig cfg = new WifiP2pConfig();
                cfg.deviceAddress = addr;
                cfg.wps.setup = WpsInfo.PBC;
                p2p.connect(p2pChannel, cfg, new WifiP2pManager.ActionListener() {
                    public void onSuccess() { Log.i("phonefs", "p2p connect onSuccess"); requestGroupInfo(); }
                    public void onFailure(int reason) { Log.e("phonefs", "p2p connect fail " + reason); }
                });
            }
        } catch (Exception e) { Log.e("phonefs", "p2pCmd err", e); }
    }

    private void requestPeers() {
        try {
            p2p.requestPeers(p2pChannel, new WifiP2pManager.PeerListListener() {
                public void onPeersAvailable(WifiP2pDeviceList peers) {
                    StringBuilder sb = new StringBuilder();
                    for (WifiP2pDevice d : peers.getDeviceList()) {
                        sb.append(d.deviceName).append("|").append(d.deviceAddress).append("|").append(d.status).append("\n");
                    }
                    Log.i("phonefs", "P2P peers: " + sb.toString());
                    writeFile("p2p_peers.txt", sb.toString());
                }
            });
        } catch (Exception e) { Log.e("phonefs", "requestPeers err", e); }
    }

    // ------------------------------------------------- LocalOnlyHotspot (Android 8+)
    private WifiManager.LocalOnlyHotspotReservation lohRes;
    private void startLocalOnlyHotspot() {
        try {
            WifiManager wm = (WifiManager) getApplicationContext().getSystemService(Context.WIFI_SERVICE);
            wm.startLocalOnlyHotspot(new WifiManager.LocalOnlyHotspotCallback() {
                @Override
                public void onStarted(WifiManager.LocalOnlyHotspotReservation reservation) {
                    lohRes = reservation;
                    WifiConfiguration cfg = reservation.getWifiConfiguration();
                    String ssid = cfg.SSID;
                    String pass = cfg.preSharedKey;
                    Log.i("phonefs", "LOH started " + ssid + " / " + pass);
                    writeLoh(ssid + "\n" + pass);
                }
                @Override
                public void onStopped() { Log.i("phonefs", "LOH stopped"); }
                @Override
                public void onFailed(int reason) { Log.e("phonefs", "LOH failed " + reason); writeLoh("fail " + reason); }
            }, new Handler(Looper.getMainLooper()));
        } catch (Exception e) { Log.e("phonefs", "LOH err", e); }
    }

    private void writeLoh(String s) {
        try {
            File f = new File(getExternalFilesDir(null), "loh.txt");
            FileOutputStream fo = new FileOutputStream(f);
            fo.write(s.getBytes("UTF-8")); fo.close();
        } catch (Exception e) { }
    }

    // ------------------------------------------------- UDP echo probe (8789)
    static class UdpEcho extends Thread {
        final int port;
        volatile boolean on = true;
        UdpEcho(int port) { this.port = port; }
        public void run() {
            try {
                DatagramSocket ds = new DatagramSocket(port);
                byte[] buf = new byte[65535];
                while (on) {
                    DatagramPacket p = new DatagramPacket(buf, buf.length);
                    ds.receive(p);
                    String s = new String(p.getData(), 0, p.getLength(), "UTF-8").trim();
                    Log.i("phonefs", "UDP rx " + p.getLength() + " from " + p.getAddress() + " : " + s.substring(0, Math.min(60, s.length())));
                    byte[] r = ("udp-echo:" + s).getBytes("UTF-8");
                    ds.send(new DatagramPacket(r, r.length, p.getAddress(), p.getPort()));
                }
            } catch (Exception e) { Log.e("phonefs", "udp err", e); }
        }
    }

    // ------------------------------------------------- WiFi Direct (P2P) + mDNS
    private void startP2p() {
        try {
            p2p = (WifiP2pManager) getSystemService(Context.WIFI_P2P_SERVICE);
            p2pChannel = p2p.initialize(this, getMainLooper(), null);
            p2p.createGroup(p2pChannel, new WifiP2pManager.ActionListener() {
                public void onSuccess() { requestGroupInfo(); }
                public void onFailure(int reason) { Log.e("phonefs", "createGroup failed " + reason); writeP2p("createGroup fail " + reason); }
            });
        } catch (Exception e) { Log.e("phonefs", "p2p err", e); }
    }

    private void requestGroupInfo() {
        try {
            p2p.requestGroupInfo(p2pChannel, new WifiP2pManager.GroupInfoListener() {
                public void onGroupInfoAvailable(WifiP2pGroup group) {
                    if (group != null) {
                        String s = group.getNetworkName() + "\n" + group.getPassphrase() + "\n" + group.isGroupOwner();
                        Log.i("phonefs", "P2P " + s);
                        writeP2p(s);
                    }
                }
            });
        } catch (Exception e) { }
    }

    private void writeP2p(String s) {
        try {
            File f = new File(getExternalFilesDir(null), "p2p.txt");
            FileOutputStream fo = new FileOutputStream(f);
            fo.write(s.getBytes("UTF-8")); fo.close();
        } catch (Exception e) { }
    }

    private void registerNsd() {
        try {
            nsdManager = (NsdManager) getSystemService(Context.NSD_SERVICE);
            NsdServiceInfo info = new NsdServiceInfo();
            info.setServiceName("phonefs");
            info.setServiceType("_phonefs._tcp.");
            info.setPort(8788);
            nsdManager.registerService(info, NsdManager.PROTOCOL_DNS_SD, new NsdManager.RegistrationListener() {
                public void onServiceRegistered(NsdServiceInfo i) { Log.i("phonefs", "NSD registered " + i.getServiceName()); }
                public void onRegistrationFailed(NsdServiceInfo i, int e) { Log.e("phonefs", "NSD fail " + e); }
                public void onServiceUnregistered(NsdServiceInfo i) { }
                public void onUnregistrationFailed(NsdServiceInfo i, int e) { }
            });
        } catch (Exception e) { Log.e("phonefs", "nsd err", e); }
    }

    @Override
    public void onRequestPermissionsResult(int req, String[] perms, int[] grant) {
        super.onRequestPermissionsResult(req, perms, grant);
        if (req == 7) startLocalOnlyHotspot();
    }

    // ------------------------------------------------------------ server
    static class Server extends Thread {
        final int port; final File root; volatile boolean on = true; ServerSocket ss;

        Server(int port, File root) {
            this.port = port; this.root = root;
        }

        public void run() {
            try {
                ss = new ServerSocket();
                ss.setReuseAddress(true);
                ss.bind(new InetSocketAddress("0.0.0.0", port));
            } catch (Exception e) { Log.e("phonefs", "bind failed", e); on = false; return; }   // bind 放线程里: 主线程 bind 会 NetworkOnMainThreadException
            while (on) {
                try {
                    final Socket s = ss.accept();
                    new Thread(() -> {
                        try { handle(s, root); }
                        catch (Exception e) { /* ignore */ }
                        finally { try { s.close(); } catch (Exception e) { } }
                    }).start();
                } catch (Exception e) { if (!on) break; }
            }
        }

        void stopServer() { on = false; try { ss.close(); } catch (Exception e) { } }

        static String readLine(InputStream in) throws IOException {
            StringBuilder sb = new StringBuilder(); int c;
            while ((c = in.read()) != -1) {
                if (c == '\n') break;
                if (c != '\r') sb.append((char) c);
            }
            if (c == -1 && sb.length() == 0) return null;
            return sb.toString();
        }

        static volatile OrtSession clipSession = null;

        static byte[] clipEmbed(byte[] srcb, String modelPath) throws Exception {
            Bitmap bm = BitmapFactory.decodeByteArray(srcb, 0, srcb.length);
            if (bm == null) return null;
            int w = bm.getWidth(), h = bm.getHeight();
            float sc = 224f / Math.min(w, h);
            int nw = Math.round(w * sc), nh = Math.round(h * sc);
            Bitmap sbm = Bitmap.createScaledBitmap(bm, nw, nh, true);
            Bitmap cbm = Bitmap.createBitmap(sbm, (nw - 224) / 2, (nh - 224) / 2, 224, 224);
            int[] px = new int[224 * 224];
            cbm.getPixels(px, 0, 224, 0, 0, 224, 224);
            float[] in = new float[3 * 224 * 224];
            float[] mean = {0.48145466f, 0.4578275f, 0.40821073f};
            float[] std = {0.26862954f, 0.26130258f, 0.27577711f};
            for (int i = 0; i < 224 * 224; i++) {
                int p = px[i];
                in[i] = (((p >> 16) & 255) / 255f - mean[0]) / std[0];
                in[224 * 224 + i] = (((p >> 8) & 255) / 255f - mean[1]) / std[1];
                in[2 * 224 * 224 + i] = ((p & 255) / 255f - mean[2]) / std[2];
            }
            if (clipSession == null) {
                synchronized (MainActivity.class) {
                    if (clipSession == null) {
                        OrtEnvironment env = OrtEnvironment.getEnvironment();
                        OrtSession.SessionOptions opt = new OrtSession.SessionOptions();
                        opt.setIntraOpNumThreads(4);
                        clipSession = env.createSession(modelPath, opt);
                    }
                }
            }
            OnnxTensor tt = OnnxTensor.createTensor(OrtEnvironment.getEnvironment(), FloatBuffer.wrap(in), new long[]{1, 3, 224, 224});
            try {
                OrtSession.Result rr = clipSession.run(java.util.Collections.singletonMap("pixel_values", tt));
                try {
                    OnnxTensor ot = (OnnxTensor) rr.get(0);
                    float[][] out = (float[][]) ot.getValue();
                    float[] v = out[0];
                    ByteBuffer bb = ByteBuffer.allocate(v.length * 4).order(ByteOrder.LITTLE_ENDIAN);
                    for (int i = 0; i < v.length; i++) bb.putFloat(v[i]);
                    return bb.array();
                } finally { rr.close(); }
            } finally { tt.close(); }
        }

        static final int CONV_MIN_SIDE = 320;
        static final int CONV_SIZE = 512;

        static byte[] cleanConv(byte[] srcb) throws Exception {
            int orient = 1;
            try {
                ExifInterface ex = new ExifInterface(new java.io.ByteArrayInputStream(srcb));
                orient = ex.getAttributeInt(ExifInterface.TAG_ORIENTATION, ExifInterface.ORIENTATION_NORMAL);
            } catch (Throwable t) { }
            BitmapFactory.Options ob = new BitmapFactory.Options();
            ob.inJustDecodeBounds = true;
            BitmapFactory.decodeByteArray(srcb, 0, srcb.length, ob);
            if (ob.outWidth <= 0 || ob.outHeight <= 0) return null;
            if (Math.min(ob.outWidth, ob.outHeight) < CONV_MIN_SIDE) return null;
            int sample = 1;
            int mxd = Math.max(ob.outWidth, ob.outHeight);
            while (mxd / (sample * 2) >= CONV_SIZE) sample *= 2;
            BitmapFactory.Options op = new BitmapFactory.Options();
            op.inSampleSize = sample;
            Bitmap bm = BitmapFactory.decodeByteArray(srcb, 0, srcb.length, op);
            if (bm == null) return null;
            if (orient != ExifInterface.ORIENTATION_NORMAL && orient != ExifInterface.ORIENTATION_UNDEFINED) {
                Matrix m = new Matrix();
                switch (orient) {
                    case ExifInterface.ORIENTATION_FLIP_HORIZONTAL: m.postScale(-1, 1); break;
                    case ExifInterface.ORIENTATION_ROTATE_180: m.postRotate(180); break;
                    case ExifInterface.ORIENTATION_FLIP_VERTICAL: m.postScale(1, -1); break;
                    case ExifInterface.ORIENTATION_TRANSPOSE: m.postRotate(90); m.postScale(-1, 1); break;
                    case ExifInterface.ORIENTATION_ROTATE_90: m.postRotate(90); break;
                    case ExifInterface.ORIENTATION_TRANSVERSE: m.postRotate(270); m.postScale(-1, 1); break;
                    case ExifInterface.ORIENTATION_ROTATE_270: m.postRotate(270); break;
                    default: break;
                }
                Bitmap r = Bitmap.createBitmap(bm, 0, 0, bm.getWidth(), bm.getHeight(), m, true);
                if (r != bm) { bm.recycle(); bm = r; }
            }
            int w = bm.getWidth(), h = bm.getHeight();
            int s = Math.min(w, h);
            Bitmap sq = Bitmap.createBitmap(bm, (w - s) / 2, (h - s) / 2, s, s);
            if (sq != bm) bm.recycle();
            Bitmap sc = Bitmap.createScaledBitmap(sq, CONV_SIZE, CONV_SIZE, true);
            if (sc != sq) sq.recycle();
            ByteArrayOutputStream bo2 = new ByteArrayOutputStream(65536);
            sc.compress(Bitmap.CompressFormat.JPEG, 90, bo2);
            byte[] res = bo2.toByteArray();
            sc.recycle();
            return res;
        }

        static void respond(OutputStream out, int code, byte[] body) throws IOException {
            String hs = "HTTP/1.0 " + code + (code == 200 ? " OK" : " ERR")
                    + "\r\nContent-Length: " + body.length
                    + "\r\nConnection: close\r\n\r\n";
            out.write(hs.getBytes("UTF-8"));
            out.write(body);
            out.flush();
        }

        static byte[] readAll(File f) throws IOException {
            FileInputStream fi = new FileInputStream(f);
            try {
                ByteArrayOutputStream bo = new ByteArrayOutputStream();
                byte[] b = new byte[65536]; int n;
                while ((n = fi.read(b)) > 0) bo.write(b, 0, n);
                return bo.toByteArray();
            } finally { fi.close(); }
        }

        static String sha256hex(byte[] data) throws Exception {
            MessageDigest md = MessageDigest.getInstance("SHA-256");
            byte[] d = md.digest(data);
            StringBuilder sb = new StringBuilder();
            for (byte x : d) sb.append(String.format("%02x", x & 0xff));
            return sb.toString();
        }

        static void handle(Socket s, File root) throws Exception {
            s.setSoTimeout(120000);
            InputStream in = s.getInputStream();
            OutputStream out = s.getOutputStream();
            String line = readLine(in);
            if (line == null) return;
            String[] p = line.split(" ");
            if (p.length < 2) return;
            String method = p[0], path = p[1];
            String q = "";
            int qq = path.indexOf('?');
            if (qq >= 0) { q = path.substring(qq + 1); path = path.substring(0, qq); }
            long clen = -1;
            String batchIds = null, batchSizes = null;
            String h;
            while ((h = readLine(in)) != null && h.length() > 0) {
                int i = h.indexOf(':');
                if (i > 0) {
                    String hn = h.substring(0, i).trim();
                    if (hn.equalsIgnoreCase("Content-Length")) {
                        try { clen = Long.parseLong(h.substring(i + 1).trim()); } catch (Exception e) { }
                    } else if (hn.equalsIgnoreCase("X-Ids")) batchIds = h.substring(i + 1).trim();
                    else if (hn.equalsIgnoreCase("X-Sizes")) batchSizes = h.substring(i + 1).trim();
                }
            }

            // 批量上传：PUT /batch, 头 X-Ids / X-Sizes, body = 各 chunk 顺序拼接（省 per-request 开销）
            if (path.equals("/batch") && method.equals("PUT")) {
                if (clen < 0 || batchIds == null || batchSizes == null) { respond(out, 400, "batch headers".getBytes()); return; }
                String[] idarr = batchIds.split(",");
                String[] szarr = batchSizes.split(",");
                if (idarr.length != szarr.length) { respond(out, 400, "batch len".getBytes()); return; }
                byte[] body = new byte[(int) clen];
                int off = 0;
                while (off < clen) { int r = in.read(body, off, (int) (clen - off)); if (r < 0) break; off += r; }
                if (q.contains("discard")) { respond(out, 200, "ok".getBytes()); return; }   // 探针: 只收不写
                int pos = 0;
                for (int i = 0; i < idarr.length; i++) {
                    int sz = Integer.parseInt(szarr[i]);
                    String id = idarr[i];
                    if (id.length() != 64) { respond(out, 400, "bad id".getBytes()); return; }
                    byte[] chunk = new byte[sz];
                    System.arraycopy(body, pos, chunk, 0, sz); pos += sz;
                    if (!q.contains("noverify") && !sha256hex(chunk).equals(id)) { respond(out, 400, "sha mismatch".getBytes()); return; }
                    File f = new File(root, id); File tmp = new File(root, id + ".tmp");
                    FileOutputStream fo = new FileOutputStream(tmp); fo.write(chunk); fo.getFD().sync(); fo.close();
                    if (f.exists()) f.delete();
                    if (!tmp.renameTo(f)) { respond(out, 500, "rename".getBytes()); return; }
                }
                respond(out, 200, "ok".getBytes()); return;
            }

            if (path.startsWith("/chunk/")) {
                String id = path.substring(7);
                if (id.length() != 64 || id.contains("/") || id.contains("..")) { respond(out, 400, "bad id".getBytes()); return; }
                File f = new File(root, id);
                if (method.equals("GET")) {
                    if (!f.isFile()) { respond(out, 404, "no".getBytes()); return; }
                    byte[] all = readAll(f);
                    if (q.contains("half=")) {            // 纠删码: half=0/1 取半片 (D0/D1)
                        int mid = all.length / 2;
                        int st = q.contains("half=0") ? 0 : mid, en = q.contains("half=0") ? mid : all.length;
                        byte[] part = new byte[en - st];
                        System.arraycopy(all, st, part, 0, en - st);
                        respond(out, 200, part); return;
                    }
                    respond(out, 200, all); return;
                }
                if (method.equals("PUT")) {
                    if (clen < 0) { respond(out, 411, "len".getBytes()); return; }
                    ByteArrayOutputStream bo = new ByteArrayOutputStream();
                    byte[] buf = new byte[65536]; long left = clen;
                    while (left > 0) {
                        int r = in.read(buf, 0, (int) Math.min(buf.length, left));
                        if (r < 0) break;
                        bo.write(buf, 0, r); left -= r;
                    }
                    byte[] data = bo.toByteArray();
                    String sha = sha256hex(data);
                    if (!sha.equals(id)) { respond(out, 400, ("sha mismatch " + sha).getBytes()); return; }
                    File tmp = new File(root, id + ".tmp");
                    FileOutputStream fo = new FileOutputStream(tmp);
                    fo.write(data); fo.getFD().sync(); fo.close();
                    if (f.exists()) f.delete();
                    if (!tmp.renameTo(f)) { respond(out, 500, "rename".getBytes()); return; }
                    respond(out, 200, "ok".getBytes()); return;
                }
                if (method.equals("DELETE")) { f.delete(); respond(out, 200, "ok".getBytes()); return; }
                respond(out, 405, "method".getBytes()); return;
            }

            if (path.equals("/convert") && method.equals("POST")) {
                if (clen < 0) { respond(out, 411, "len".getBytes()); return; }
                byte[] srcb = new byte[(int) clen];
                int off2 = 0;
                while (off2 < clen) { int r = in.read(srcb, off2, (int) (clen - off2)); if (r < 0) break; off2 += r; }
                try {
                    long tc0 = System.currentTimeMillis();
                    byte[] res = cleanConv(srcb);
                    if (res == null) { respond(out, 422, "too_small_or_decode".getBytes()); return; }
                    Log.i("phonefs", "convert " + srcb.length + " -> " + res.length + " in " + (System.currentTimeMillis() - tc0) + "ms");
                    respond(out, 200, res);
                    return;
                } catch (Throwable e) { Log.e("phonefs", "convert err", e); respond(out, 500, String.valueOf(e).getBytes()); return; }
            }
            if (path.equals("/convertfile") && method.equals("GET")) {
                try {
                    String fp = java.net.URLDecoder.decode(q.substring(q.indexOf("p=") + 2), "UTF-8");
                    byte[] srcb = readAll(new File(fp));
                    long tc0 = System.currentTimeMillis();
                    byte[] res = cleanConv(srcb);
                    if (res == null) { respond(out, 422, "too_small_or_decode".getBytes()); return; }
                    Log.i("phonefs", "convertfile " + srcb.length + " -> " + res.length + " in " + (System.currentTimeMillis() - tc0) + "ms");
                    respond(out, 200, res);
                    return;
                } catch (Throwable e) { Log.e("phonefs", "convertfile err", e); respond(out, 500, String.valueOf(e).getBytes()); return; }
            }
            if (path.equals("/clip") && method.equals("POST")) {
                if (clen < 0) { respond(out, 411, "len".getBytes()); return; }
                byte[] srcb = new byte[(int) clen];
                int offc = 0;
                while (offc < clen) { int r = in.read(srcb, offc, (int) (clen - offc)); if (r < 0) break; offc += r; }
                try {
                    String mp = new File(root.getParentFile(), "clip_vision.onnx").getAbsolutePath();
                    long tc0 = System.currentTimeMillis();
                    byte[] res = clipEmbed(srcb, mp);
                    if (res == null) { respond(out, 400, "decode".getBytes()); return; }
                    Log.i("phonefs", "clip " + srcb.length + " -> " + res.length + " in " + (System.currentTimeMillis() - tc0) + "ms");
                    respond(out, 200, res);
                    return;
                } catch (Throwable e) { Log.e("phonefs", "clip err", e); respond(out, 500, String.valueOf(e).getBytes()); return; }
            }
            if (path.equals("/ping")) { respond(out, 200, "pong".getBytes()); return; }
            if (path.equals("/stat")) {
                File[] fs = root.listFiles();
                String json = "{\"root\":\"" + root.getAbsolutePath() + "\",\"free\":" + freeBytes(root)
                        + ",\"chunks\":" + (fs == null ? 0 : fs.length) + "}";
                respond(out, 200, json.getBytes("UTF-8")); return;
            }
            if (path.equals("/list")) {
                StringBuilder sb = new StringBuilder();
                File[] fs = root.listFiles();
                if (fs != null) for (File f : fs) if (f.getName().length() == 64) sb.append(f.getName()).append('\n');
                respond(out, 200, sb.toString().getBytes("UTF-8")); return;
            }
            respond(out, 404, "?".getBytes());
        }
    }
}
