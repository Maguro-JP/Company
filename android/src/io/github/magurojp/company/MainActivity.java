package io.github.magurojp.company;

import android.app.Activity;
import android.content.SharedPreferences;
import android.net.Uri;
import android.os.Bundle;
import android.view.View;
import android.view.inputmethod.EditorInfo;
import android.webkit.CookieManager;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.EditText;
import android.widget.TextView;

import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.net.InterfaceAddress;
import java.net.NetworkInterface;
import java.net.SocketTimeoutException;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * PC の Company が家の中のネットワークに開く「スマホの口」を開くだけの殻。
 *
 * 画面も中身も PC が出す。この殻がするのは、PC を探すこと（番地を打たせないため）と、
 * 家の中の番地にしかつながないこと（外のサイトを開く道具にしないため）の 2 つ。
 */
public class MainActivity extends Activity {
    static final int PORT = 8787;
    static final String PROBE = "COMPANY-PHONE?";
    static final String REPLY = "COMPANY-PHONE!";
    private static final Pattern ADDRESS = Pattern.compile("^(\\d{1,3}(?:\\.\\d{1,3}){3})(?::(\\d{1,5}))?$");

    private WebView web;
    private View panel;
    private View busy;
    private View manual;
    private TextView message;
    private EditText address;
    private SharedPreferences prefs;
    private String current = "";
    private boolean retried;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        setContentView(R.layout.main);
        prefs = getSharedPreferences("company", MODE_PRIVATE);
        web = findViewById(R.id.web);
        panel = findViewById(R.id.panel);
        busy = findViewById(R.id.busy);
        manual = findViewById(R.id.manual);
        message = findViewById(R.id.message);
        address = findViewById(R.id.address);

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        // PC のページが「アプリの中」と分かるようにする（アプリを入れる案内を出さないため）
        s.setUserAgentString(s.getUserAgentString() + " CompanyApp");
        CookieManager.getInstance().setAcceptCookie(true);
        web.setWebViewClient(new Client());

        findViewById(R.id.find).setOnClickListener(v -> find());
        findViewById(R.id.open).setOnClickListener(v -> openTyped());
        address.setOnEditorActionListener((v, action, event) -> {
            if (action == EditorInfo.IME_ACTION_GO) {
                openTyped();
                return true;
            }
            return false;
        });

        String saved = prefs.getString("address", "");
        if (saved.isEmpty()) {
            find();
        } else {
            open(saved);
        }
    }

    @Override
    protected void onPause() {
        super.onPause();
        CookieManager.getInstance().flush();  // つないだ合言葉を、閉じても残す
    }

    @Override
    public void onBackPressed() {
        if (panel.getVisibility() != View.VISIBLE && web.canGoBack()) {
            web.goBack();
        } else {
            super.onBackPressed();
        }
    }

    /** 「192.168.1.10」か「192.168.1.10:8787」の形で、家の中の番地のときだけ host:port にして返す。違えば null。 */
    static String normalize(String typed) {
        Matcher m = ADDRESS.matcher(typed == null ? "" : typed.trim());
        if (!m.matches()) {
            return null;
        }
        int[] p = new int[4];
        String[] parts = m.group(1).split("\\.");
        for (int i = 0; i < 4; i++) {
            p[i] = Integer.parseInt(parts[i]);
            if (p[i] > 255) {
                return null;
            }
        }
        boolean local = p[0] == 10 || p[0] == 127 || (p[0] == 192 && p[1] == 168)
                || (p[0] == 172 && p[1] >= 16 && p[1] <= 31) || (p[0] == 169 && p[1] == 254);
        if (!local) {
            return null;
        }
        int port = m.group(2) == null ? PORT : Integer.parseInt(m.group(2));
        if (port < 1 || port > 65535) {
            return null;
        }
        return m.group(1) + ":" + port;
    }

    private void openTyped() {
        String addr = normalize(address.getText().toString());
        if (addr == null) {
            showManual(getString(R.string.not_local));
            return;
        }
        open(addr);
    }

    private void open(String addr) {
        String ok = normalize(addr);
        if (ok == null) {
            showManual(getString(R.string.not_local));
            return;
        }
        current = ok;
        prefs.edit().putString("address", ok).apply();
        panel.setVisibility(View.GONE);
        web.loadUrl("http://" + ok + "/");
    }

    private void showManual(String text) {
        message.setText(text);
        busy.setVisibility(View.GONE);
        manual.setVisibility(View.VISIBLE);
        panel.setVisibility(View.VISIBLE);
    }

    /** PC を探す。見つかればそのまま開き、見つからなければ番地を打てる欄を出す。 */
    private void find() {
        message.setText(R.string.finding);
        busy.setVisibility(View.VISIBLE);
        manual.setVisibility(View.GONE);
        panel.setVisibility(View.VISIBLE);
        new Thread(() -> {
            final String found = discover();
            runOnUiThread(() -> {
                if (isFinishing()) {
                    return;
                }
                if (found != null) {
                    retried = false;
                    open(found);
                } else {
                    showManual(getString(R.string.not_found));
                }
            });
        }).start();
    }

    /** 家の中のネットワークに「Company はいますか」と呼びかけ、答えた PC の host:port を返す。いなければ null。 */
    static String discover() {
        try (DatagramSocket socket = new DatagramSocket()) {
            socket.setBroadcast(true);
            socket.setSoTimeout(600);
            byte[] probe = PROBE.getBytes(StandardCharsets.UTF_8);
            List<InetAddress> targets = new ArrayList<>();
            targets.add(InetAddress.getByName("255.255.255.255"));
            for (NetworkInterface nif : Collections.list(NetworkInterface.getNetworkInterfaces())) {
                if (!nif.isUp() || nif.isLoopback()) {
                    continue;
                }
                for (InterfaceAddress ia : nif.getInterfaceAddresses()) {
                    if (ia.getBroadcast() != null) {
                        targets.add(ia.getBroadcast());
                    }
                }
            }
            byte[] buf = new byte[64];
            for (int attempt = 0; attempt < 4; attempt++) {
                for (InetAddress target : targets) {
                    try {
                        socket.send(new DatagramPacket(probe, probe.length, target, PORT));
                    } catch (Exception ignored) {
                        // この口からは出せないだけ。ほかの口で続ける
                    }
                }
                try {
                    DatagramPacket reply = new DatagramPacket(buf, buf.length);
                    socket.receive(reply);
                    String text = new String(reply.getData(), 0, reply.getLength(), StandardCharsets.UTF_8).trim();
                    if (text.startsWith(REPLY)) {
                        String port = text.substring(REPLY.length()).trim();
                        String addr = normalize(reply.getAddress().getHostAddress() + (port.isEmpty() ? "" : ":" + port));
                        if (addr != null) {
                            return addr;
                        }
                    }
                } catch (SocketTimeoutException waitMore) {
                    // 答えが無い。もう一度呼びかける
                }
            }
        } catch (Exception e) {
            return null;
        }
        return null;
    }

    private class Client extends WebViewClient {
        @Override
        public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
            Uri url = request.getUrl();
            if ("company".equals(url.getScheme())) {  // ページの「別の PC につなぐ」
                prefs.edit().remove("address").apply();
                find();
                return true;
            }
            // つないだ PC の中だけを開く。ほかは開かない
            return !("http".equals(url.getScheme()) && current.equals(url.getHost() + ":" + url.getPort()));
        }

        @Override
        public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
            if (!request.isForMainFrame()) {
                return;
            }
            view.loadUrl("about:blank");
            if (!retried) {
                // PC の番地は変わることがある（ルーターが配り直す）。1 回だけ探し直す
                retried = true;
                find();
            } else {
                showManual(getString(R.string.unreachable, current));
            }
        }

        @Override
        public void onPageFinished(WebView view, String url) {
            if (url != null && url.startsWith("http://")) {
                retried = false;
            }
        }
    }
}
