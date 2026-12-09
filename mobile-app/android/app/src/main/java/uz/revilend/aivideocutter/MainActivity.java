package uz.revilend.aivideocutter;

import android.os.Bundle;
import com.getcapacitor.BridgeActivity;

public class MainActivity extends BridgeActivity {
    @Override
    public void onCreate(Bundle savedInstanceState) {
        registerPlugin(VideoCutterPlugin.class);
        super.onCreate(savedInstanceState);
    }
}
