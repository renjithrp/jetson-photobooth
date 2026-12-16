// "get live view and OSD with http" sample
#include "httplib.h"  // https://github.com/yhirose/cpp-httplib

#include <arpa/inet.h>   // inet_addr for the Wi-Fi/network camera fallback
#include <cctype>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <future>
#include <iostream>
#include <mutex>
#include <sstream>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

#if !defined(__APPLE__)
  #if defined(USE_EXPERIMENTAL_FS) // for jetson
    #include <experimental/filesystem>
    namespace fs = std::experimental::filesystem;
  #else
    #include <filesystem>
    namespace fs = std::filesystem;
  #endif
#endif

#if defined(__APPLE__) || defined(__linux__)
  #include <unistd.h>
#endif

// macro for multibyte character
#if defined(_WIN32) || defined(_WIN64)
  using CrString = std::wstring;
  #define CRSTR(s) L ## s
  #define CrCout std::wcout
  #define DELIMITER CRSTR("\\")
#else
  using CrString = std::string;
  #define CRSTR(s) s
  #define CrCout std::cout
  #define DELIMITER CRSTR("/")
#endif


#include "CrDeviceProperty.h"
#include "CameraRemote_SDK.h"
#include "IDeviceCallback.h"
#include "CrDebugString.h"   // use CrDebugString.cpp

#define PrintError(msg, err) { fprintf(stderr, "Error in %s(%d):" msg ",%s\n", __FUNCTION__, __LINE__, (err ? CrErrorString(err).c_str():"")); }
#define GotoError(msg, err) { PrintError(msg, err); goto Error; }

bool  m_connected = false;
CrString m_modelId;
int64_t  m_device_handle = 0;

std::mutex m_eventPromiseMutex;
uint32_t m_setDPCode = 0;
std::promise<void>* m_eventPromise = nullptr;
void setEventPromise(std::promise<void>* dp)
{
    std::lock_guard<std::mutex> lock(m_eventPromiseMutex);
    m_eventPromise = dp;
}

std::promise<void>* m_lvPromise = nullptr;
std::mutex m_lvPromiseMutex;
int lvType = 0;
#include <csignal>
volatile std::sig_atomic_t g_stop = 0;
static void _onsig(int) { g_stop = 1; }
void setLvPromise(std::promise<void>* dp)
{
    std::lock_guard<std::mutex> lock(m_lvPromiseMutex);
    m_lvPromise = dp;
}

// ---- capture coordination (unified daemon: live view + capture, one session) ----
#include <atomic>
std::mutex g_sdk;                       // serialize SDK access (live view vs capture)
std::atomic<bool> g_capturing(false);   // pause live view while a shot is taken

// Pre-focus hold: /prefocus locks S1, waits for focus, and KEEPS S1 locked so the
// capture that follows (the countdown's end) skips its AF wait — the shutter fires
// right on the kiosk's "smile" cue instead of ~1s after it. If no capture consumes
// the hold, the keep-alive loop auto-releases it (abandoned countdown).
std::atomic<bool> g_prefocusHeld(false);
std::atomic<long long> g_prefocusExpiresMs(0);
static long long _nowMs()
{
    return std::chrono::duration_cast<std::chrono::milliseconds>(
        std::chrono::steady_clock::now().time_since_epoch()).count();
}

// ---- capture timing (latency log) ----
// Monotonic microseconds. Each /capture reports its stages as milliseconds since the
// request arrived; the backend (backend/perf.py) places them on its own timeline.
static long long _nowUs()
{
    return std::chrono::duration_cast<std::chrono::microseconds>(
        std::chrono::steady_clock::now().time_since_epoch()).count();
}
std::atomic<long long> g_dlDoneUs(0);   // set by OnCompleteDownload
struct CapTiming {
    long long req = 0;      // /capture received
    long long locked = 0;   // SDK mutex taken (live view out of the way)
    long long af = 0;       // focus wait over (or skipped: pre-focus was held)
    long long s2down = 0;   // about to hand S2 "down" to the SDK
    long long s2ack = 0;    // that SDK call returned
    long long dl = 0;       // OnCompleteDownload fired
    long long ready = 0;    // camera released for the next capture
    bool prefocus = false;
    int s2err = 0;
};

std::mutex m_focusPromiseMutex;
std::promise<void>* m_focusPromise = nullptr;
void setFocusPromise(std::promise<void>* dp)
{
    std::lock_guard<std::mutex> lock(m_focusPromiseMutex);
    m_focusPromise = dp;
}

std::mutex m_dlPromiseMutex;
std::promise<void>* m_dlPromise = nullptr;
std::string m_lastFile;
void setDlPromise(std::promise<void>* dp)
{
    std::lock_guard<std::mutex> lock(m_dlPromiseMutex);
    m_dlPromise = dp;
}

SCRSDK::CrError _getDeviceProperty(int64_t device_handle, uint32_t code, SCRSDK::CrDeviceProperty* devProp)
{
    std::int32_t nprop = 0;
    SCRSDK::CrDeviceProperty* prop_list = nullptr;
    SCRSDK::CrError err = SCRSDK::GetSelectDeviceProperties(device_handle, 1, &code, &prop_list, &nprop);
    if(err) GotoError("", err);
    if(prop_list && nprop >= 1) {
        *devProp = prop_list[0];
    }
Error:
    if(prop_list) SCRSDK::ReleaseDeviceProperties(device_handle, prop_list);
    return err;
}

SCRSDK::CrError _setDeviceProperty(int64_t device_handle, uint32_t code, uint64_t data, bool blocking=true)
{
    int result = SCRSDK::CrError_Generic_Unknown;
    SCRSDK::CrError err = 0;
    std::promise<void> eventPromise;
    std::future<void> eventFuture = eventPromise.get_future();
    std::future_status status;

    SCRSDK::CrDeviceProperty devProp;

    err = _getDeviceProperty(device_handle, code, &devProp);
    if(err) GotoError("", err);
    if (blocking && devProp.GetCurrentValue() == data) {
        std::cout << "skipped\n";
        return 0;
    }

    if(blocking) {
        std::lock_guard<std::mutex> lock(m_eventPromiseMutex);
        m_setDPCode = code;
        m_eventPromise = &eventPromise;
    }

    devProp.SetCurrentValue(data);
    err = SCRSDK::SetDeviceProperty(device_handle, &devProp);
    if(err) GotoError("", err);

    if(!blocking) return 0;

    status = eventFuture.wait_for(std::chrono::milliseconds(3000));
    if(status != std::future_status::ready) GotoError("timeout", 0);

    try{
        eventFuture.get();
    } catch(const std::exception&) GotoError("", 0);
    std::cout << "OK\n";

    result = 0;
Error:
    setEventPromise(nullptr);
    return result;
}

class DeviceCallback : public SCRSDK::IDeviceCallback
{
public:
    DeviceCallback() {};
    ~DeviceCallback() {};

    void OnConnected(SCRSDK::DeviceConnectionVersioin version)
    {
        CrCout << "Connected to " << m_modelId << "\n";
        m_connected = true;
        std::lock_guard<std::mutex> lock(m_eventPromiseMutex);
        if(m_eventPromise) {
            m_eventPromise->set_value();
            m_eventPromise = nullptr;
        }
    }

    void OnError(CrInt32u error)
    {
        printf("Connection error:%s\n", CrErrorString(error).c_str());
        std::lock_guard<std::mutex> lock(m_eventPromiseMutex);
        if(m_eventPromise) {
            m_eventPromise->set_exception(std::make_exception_ptr(std::runtime_error("error")));
            m_eventPromise = nullptr;
        }
    }

    void OnDisconnected(CrInt32u error)
    {
        CrCout << "Disconnected from " << m_modelId << "\n";
        m_connected = false;
        // Seamless plug-and-play: if the camera drops (battery dies, powered off, USB
        // glitch), exit so systemd restarts us and we re-enumerate + reconnect on our
        // own — no manual device/camera restart needed. (Harmless during clean shutdown,
        // where g_stop is already set.)
        g_stop = 1;
        std::lock_guard<std::mutex> lock(m_eventPromiseMutex);
        if(m_eventPromise) {
            m_eventPromise->set_value();
            m_eventPromise = nullptr;
        }
    }

    void OnCompleteDownload(CrChar* filename, CrInt32u type )
    {
        g_dlDoneUs = _nowUs();          // before any I/O, so the log line doesn't skew it
        CrCout << "OnCompleteDownload:" << filename << "\n";
        std::lock_guard<std::mutex> lock(m_dlPromiseMutex);
        m_lastFile = std::string((char*)filename);
        if(m_dlPromise) {
            m_dlPromise->set_value();
            m_dlPromise = nullptr;
        }
    }

    void OnNotifyContentsTransfer(CrInt32u notify, SCRSDK::CrContentHandle contentHandle, CrChar* filename)
    {
        std::cout << "OnNotifyContentsTransfer.\n";
    }

    void OnWarning(CrInt32u warning)
    {
        if (warning == SCRSDK::CrWarning_Connect_Reconnecting) {
            CrCout << "Reconnecting to " << m_modelId << "\n";
            return;
        }
    }

    void OnWarningExt(CrInt32u warning, CrInt32 param1, CrInt32 param2, CrInt32 param3) {}
    void OnLvPropertyChanged() {}
    void OnLvPropertyChangedCodes(CrInt32u num, CrInt32u* codes) {}
    void OnPropertyChanged() {}
    void OnPropertyChangedCodes(CrInt32u num, CrInt32u* codes)
    {
        for(uint32_t i = 0; i < num; ++i) {
            {
                std::lock_guard<std::mutex> lock(m_eventPromiseMutex);
                if(m_setDPCode && m_setDPCode == codes[i]) {
                    m_setDPCode = 0;
                    if(m_eventPromise) {
                        m_eventPromise->set_value();
                        m_eventPromise = nullptr;
                    }
                }
            }
            // autofocus achieved -> release the AF wait in doCapture()
            if(codes[i] == SCRSDK::CrDeviceProperty_FocusIndication) {
                SCRSDK::CrDeviceProperty dp;
                if(_getDeviceProperty(m_device_handle, codes[i], &dp) != 0) continue;
                auto v = dp.GetCurrentValue();
                if(v == SCRSDK::CrFocusIndicator_Focused_AF_S ||
                   v == SCRSDK::CrFocusIndicator_Focused_AF_C) {
                    std::lock_guard<std::mutex> lock(m_focusPromiseMutex);
                    if(m_focusPromise) {
                        m_focusPromise->set_value();
                        m_focusPromise = nullptr;
                    }
                }
            }
        }
    }
    void OnNotifyMonitorUpdated(CrInt32u type, CrInt32u frameNo)
    {
        if(type == lvType) {
    //  printf("%x", frameNo & 0xF);
            std::lock_guard<std::mutex> lock(m_lvPromiseMutex);
            if(m_lvPromise) {
                m_lvPromise->set_value();
                m_lvPromise = nullptr;
            }
        }
    }

};

// Keep-alive: the A7R IV auto-powers-off / sleeps its sensor after idle even while
// the PC-Remote session is up — which stops live view. A brief shutter half-press
// (S1) pulse counts as remote activity and resets the camera's power-save timer, so
// live view keeps flowing during quiet periods. Interval is overridable via
// BOOTH_KEEPALIVE_SEC (0 = disable).
int g_keepaliveMs = 25000;
std::thread* keepAliveThread = nullptr;
void keep_alive_loop()
{
    int waited = 0;
    while(!g_stop) {
        std::this_thread::sleep_for(std::chrono::milliseconds(200));
        // Auto-release an unconsumed pre-focus hold (countdown was abandoned) so S1
        // isn't left half-pressed forever.
        if(g_prefocusHeld && _nowMs() > g_prefocusExpiresMs) {
            std::lock_guard<std::mutex> sdklock(g_sdk);
            if(g_prefocusHeld.exchange(false)) {
                SCRSDK::CrDeviceProperty dp;
                if(_getDeviceProperty(m_device_handle, SCRSDK::CrDeviceProperty_S1, &dp) == 0) {
                    dp.SetCurrentValue(SCRSDK::CrLockIndicator_Unlocked);
                    SCRSDK::SetDeviceProperty(m_device_handle, &dp);
                }
                g_capturing = false;
                printf("[daemon] pre-focus hold expired, S1 released\n");
            }
        }
        if(g_keepaliveMs <= 0) continue;
        waited += 200;
        if(waited < g_keepaliveMs) continue;
        waited = 0;
        if(g_capturing) continue;                 // a capture drives its own S1
        std::lock_guard<std::mutex> sdklock(g_sdk);
        if(g_capturing) continue;
        SCRSDK::CrDeviceProperty devProp;
        if(_getDeviceProperty(m_device_handle, SCRSDK::CrDeviceProperty_S1, &devProp) != 0)
            continue;
        devProp.SetCurrentValue(SCRSDK::CrLockIndicator_Locked);
        SCRSDK::SetDeviceProperty(m_device_handle, &devProp);
        std::this_thread::sleep_for(std::chrono::milliseconds(40));
        devProp.SetCurrentValue(SCRSDK::CrLockIndicator_Unlocked);
        SCRSDK::SetDeviceProperty(m_device_handle, &devProp);
    }
}

CrString _getModelId(const SCRSDK::ICrCameraObjectInfo* objInfo)
{
    CrString id;
    if (CrString(objInfo->GetConnectionTypeName()) == CRSTR("IP")) {
        id = CrString(objInfo->GetMACAddressChar());
    } else {
        id = CrString((CrChar*)objInfo->GetId());
    }
    return CrString(objInfo->GetModel()).append(CRSTR(" (")).append(id).append(CRSTR(")"));
}

SCRSDK::CrError _getIdPassword(SCRSDK::ICrCameraObjectInfo* objInfo, std::string& fingerprint, std::string& userId, std::string& userPassword)
{
    char fpBuff[128] = {0};
    CrInt32u fpLen = 0;
    SCRSDK::CrError err = SCRSDK::GetFingerprint(objInfo, fpBuff, &fpLen);
    if(err) GotoError("", err);
    fingerprint = std::string(fpBuff, fpLen);

    std::cout << "fingerprint: " << fingerprint.c_str() << "\n";
    std::cout << "id:";       std::getline(std::cin, userId);
    std::cout << "password:"; std::getline(std::cin, userPassword);
    return 0;
Error:
    return err;
}

SCRSDK::CrError _getLiveView(int64_t device_handle, CrString path)
{
    int result = SCRSDK::CrError_Generic_Unknown;
    SCRSDK::CrError err = 0;
    CrInt32 num = 0;
    SCRSDK::CrLiveViewProperty* property = nullptr;
    SCRSDK::CrImageInfo imageInfo;
    SCRSDK::CrImageDataBlock image_data;
    CrInt32u bufSize = 0;
    CrInt8u* image_buff = nullptr;

    err = SCRSDK::GetLiveViewProperties(device_handle, &property, &num);  if(err) GotoError("", err);
    SCRSDK::ReleaseLiveViewProperties(device_handle, property);

    err = SCRSDK::GetLiveViewImageInfo(device_handle, &imageInfo);  if(err) GotoError("", err);
    bufSize = imageInfo.GetBufferSize();
    if (bufSize <= 0) GotoError("", 0);

    image_buff = new CrInt8u[bufSize];
    if (!image_buff) GotoError("", 0);

    image_data.SetData(image_buff);
    image_data.SetSize(bufSize);

    err = SCRSDK::GetLiveViewImage(device_handle, &image_data);  if(err) GotoError("", err);
    if (image_data.GetSize() <= 0) GotoError("", 0);

    {
        path.append(DELIMITER CRSTR("LiveView000000.JPG"));
        std::ofstream file(path, std::ios::out | std::ios::binary);
        if (file.bad()) GotoError("", 0);
        file.write((char*)image_data.GetImageData(), image_data.GetImageSize());
        file.close();
        CrCout << path.data() << '\n';
    }
    result = 0;
Error:
    if(image_buff) delete[] image_buff;
    return result;
}

SCRSDK::CrError _getOsdImage(int64_t device_handle, CrString path)
{
    int result = SCRSDK::CrError_Generic_Unknown;
    SCRSDK::CrError err = 0;
    SCRSDK::CrDeviceProperty devProp;
    SCRSDK::CrOSDImageDataBlock image_data;
    CrInt8u* image_buff = nullptr;

    err = _getDeviceProperty(device_handle, SCRSDK::CrDeviceProperty_OSDImageMode, &devProp);
    if(err) GotoError("", err);

    if (devProp.GetCurrentValue() != SCRSDK::CrOSDImageMode_On)
        GotoError("please turn on OSD image", 0);

    image_buff = new CrInt8u[CR_OSD_IMAGE_MAX_SIZE]; if(!image_buff) GotoError("", 0);
    image_data.SetData(image_buff);

    err = SCRSDK::GetOSDImage(device_handle, &image_data); if(err) GotoError("", err);
    if (image_data.GetImageSize() <= 0) GotoError("", 0);

    {
        path.append(DELIMITER CRSTR("OSDImage000000.PNG"));
        std::ofstream file(path, std::ios::out | std::ios::binary);
        if (file.bad()) GotoError("", 0)
        file.write((char*)image_data.GetImageData(), image_data.GetImageSize());
        file.close();
        CrCout << path.data() << '\n';
    }
    result = 0;
Error:
    if(image_buff) delete[] image_buff;
    return result;
}

//-------------------------------

#include <atomic>

std::atomic<bool> running(true);

SCRSDK::CrError _getLiveView2(int64_t device_handle, CrInt8u** lv_image, CrInt32u* lv_size)
{
    int result = SCRSDK::CrError_Generic_Unknown;
    SCRSDK::CrError err = 0;
    CrInt32 num = 0;
    SCRSDK::CrLiveViewProperty* property = nullptr;
    SCRSDK::CrImageInfo imageInfo;
    SCRSDK::CrImageDataBlock image_data;
    CrInt32u bufSize = 0;
    CrInt8u* image_buff = nullptr;

    err = SCRSDK::GetLiveViewProperties(device_handle, &property, &num);  if(err) GotoError("", err);
    SCRSDK::ReleaseLiveViewProperties(device_handle, property);

    err = SCRSDK::GetLiveViewImageInfo(device_handle, &imageInfo);  if(err) GotoError("", err);
    bufSize = imageInfo.GetBufferSize();
    if (bufSize <= 0) GotoError("", 0);

    image_buff = new CrInt8u[bufSize];
    if (!image_buff) GotoError("", 0);

    image_data.SetData(image_buff);
    image_data.SetSize(bufSize);

    err = SCRSDK::GetLiveViewImage(device_handle, &image_data);  if(err) GotoError("", err);
    if (image_data.GetSize() <= 0) GotoError("", 0);

    *lv_size = image_data.GetImageSize();
    *lv_image = new CrInt8u[*lv_size];
    if(!*lv_image) GotoError("", 0);
    memcpy(*lv_image, image_data.GetImageData(), *lv_size);
    result = 0;
Error:
    if(image_buff) delete[] image_buff;
    return result;
}

SCRSDK::CrError _getOsdImage2(int64_t device_handle, CrInt8u** lv_image, CrInt32u* lv_size)
{
    int result = SCRSDK::CrError_Generic_Unknown;
    SCRSDK::CrError err = 0;
    SCRSDK::CrDeviceProperty devProp;
    SCRSDK::CrOSDImageDataBlock image_data;
    CrInt8u* image_buff = nullptr;

    err = _getDeviceProperty(device_handle, SCRSDK::CrDeviceProperty_OSDImageMode, &devProp);
    if(err) GotoError("", err);

    if (devProp.GetCurrentValue() != SCRSDK::CrOSDImageMode_On)
        GotoError("please turn on OSD image", 0);

    image_buff = new CrInt8u[CR_OSD_IMAGE_MAX_SIZE]; if(!image_buff) GotoError("", 0);
    image_data.SetData(image_buff);

    err = SCRSDK::GetOSDImage(device_handle, &image_data); if(err) GotoError("", err);
    if (image_data.GetImageSize() <= 0) GotoError("", 0);

    *lv_size = image_data.GetImageSize();
    *lv_image = new CrInt8u[*lv_size];
    if(!*lv_image) GotoError("", 0);
    memcpy(*lv_image, image_data.GetImageData(), *lv_size);
    result = 0;
Error:
    if(image_buff) delete[] image_buff;
    return result;
}

bool streamLiveview(size_t offset, httplib::DataSink &sink)
{
    // Always return true so the MJPEG connection stays alive (a dropped frame must
    // not end the stream); pause cleanly while a capture holds the camera.
    if(g_capturing) {
        std::this_thread::sleep_for(std::chrono::milliseconds(200));
        return true;
    }

    SCRSDK::CrError err = 0;
    CrInt8u* image_buff = nullptr;
    CrInt32u bufSize = 0;

    // Wait briefly for a monitor-update notification, then pull the current frame
    // REGARDLESS — some camera states stop sending OnNotifyMonitorUpdated but still
    // serve GetLiveViewImage, so a pure push model goes dark. Pulling on timeout keeps
    // live view flowing as long as the camera produces any image at all.
    std::promise<void> lvPromise;
    std::future<void> lvFuture = lvPromise.get_future();
    setLvPromise(&lvPromise);
    auto status = lvFuture.wait_for(std::chrono::milliseconds(700));
    setLvPromise(nullptr);

    {
        std::lock_guard<std::mutex> sdklock(g_sdk);        // serialize with capture
        if(g_capturing) return true;
        if(lvType == 0)
            err = _getLiveView2(m_device_handle, &image_buff, &bufSize);
        else
            err = _getOsdImage2(m_device_handle, &image_buff, &bufSize);
    }
    if(err || !image_buff) {
        delete[] image_buff;
        // throttled diagnostic: are we getting notifications? is the pull empty?
        static int emptyN = 0;
        if(++emptyN % 15 == 0)
            fprintf(stderr, "[lv] no image yet (pull err=%d, notify=%d)\n",
                    (int)err, status == std::future_status::ready);
        return true;
    }

    char buf[256] = {0};
    const char* ctype = (lvType == 0) ? "image/jpeg" : "image/png";
    int len = snprintf(buf, sizeof(buf), "--frame\r\nContent-Type: %s\r\n"
                       "Content-Length: %d\r\n\r\n", ctype, bufSize);
    sink.write(buf, len);
    sink.write((char*)image_buff, bufSize);
    sink.write("\r\n", 2);
    delete[] image_buff;
    return true;
}

// AF + shutter + wait for the image to download to the host. Holds the SDK mutex
// so live view pauses only for the duration of the shot (no session hand-off).
bool doCapture(std::string& outFile, CapTiming& tm)
{
    std::lock_guard<std::mutex> sdklock(g_sdk);
    tm.locked = _nowUs();
    g_capturing = true;
    bool ok = false;
    SCRSDK::CrDeviceProperty devProp;

    // --- autofocus: lock S1, wait for focus indication ---
    // Skipped when /prefocus already locked S1 and confirmed focus during the
    // countdown: the shutter then fires immediately, on the kiosk's cue.
    bool preHeld = g_prefocusHeld.exchange(false);
    if(!preHeld) {
        std::promise<void> fp;
        std::future<void> ff = fp.get_future();
        setFocusPromise(&fp);
        if(_getDeviceProperty(m_device_handle, SCRSDK::CrDeviceProperty_S1, &devProp) == 0) {
            devProp.SetCurrentValue(SCRSDK::CrLockIndicator_Locked);
            SCRSDK::SetDeviceProperty(m_device_handle, &devProp);
        }
        ff.wait_for(std::chrono::milliseconds(3000));   // best-effort focus
        setFocusPromise(nullptr);
    } else {
        printf("[daemon] capture using pre-focus hold (AF wait skipped)\n");
    }
    tm.prefocus = preHeld;
    tm.af = _nowUs();

    // --- shutter: S2 down/up, wait for download to host ---
    {
        std::promise<void> dp;
        std::future<void> df = dp.get_future();
        {
            std::lock_guard<std::mutex> l(m_dlPromiseMutex);
            m_lastFile.clear();
            m_dlPromise = &dp;
        }
        g_dlDoneUs = 0;
        tm.s2down = _nowUs();
        tm.s2err = (int)SCRSDK::SendCommand(m_device_handle, SCRSDK::CrCommandId_Release, SCRSDK::CrCommandParam_Down);
        tm.s2ack = _nowUs();
        std::this_thread::sleep_for(std::chrono::milliseconds(35));
        SCRSDK::SendCommand(m_device_handle, SCRSDK::CrCommandId_Release, SCRSDK::CrCommandParam_Up);
        // release S1
        if(_getDeviceProperty(m_device_handle, SCRSDK::CrDeviceProperty_S1, &devProp) == 0) {
            devProp.SetCurrentValue(SCRSDK::CrLockIndicator_Unlocked);
            SCRSDK::SetDeviceProperty(m_device_handle, &devProp);
        }
        auto st = df.wait_for(std::chrono::milliseconds(30000));
        setDlPromise(nullptr);
        if(st == std::future_status::ready) {
            outFile = m_lastFile;
            ok = true;
            tm.dl = g_dlDoneUs.load();
        }
    }

    g_capturing = false;
    tm.ready = _nowUs();
    return ok;
}

// Autofocus only (S1 lock + wait focus), for the remote "Focus" button.
bool doFocus()
{
    std::lock_guard<std::mutex> sdklock(g_sdk);
    g_capturing = true;
    bool focused = false;
    SCRSDK::CrDeviceProperty devProp;
    std::promise<void> fp;
    std::future<void> ff = fp.get_future();
    setFocusPromise(&fp);
    if(_getDeviceProperty(m_device_handle, SCRSDK::CrDeviceProperty_S1, &devProp) == 0) {
        devProp.SetCurrentValue(SCRSDK::CrLockIndicator_Locked);
        SCRSDK::SetDeviceProperty(m_device_handle, &devProp);
    }
    if(ff.wait_for(std::chrono::milliseconds(3000)) == std::future_status::ready) focused = true;
    setFocusPromise(nullptr);
    if(_getDeviceProperty(m_device_handle, SCRSDK::CrDeviceProperty_S1, &devProp) == 0) {
        devProp.SetCurrentValue(SCRSDK::CrLockIndicator_Unlocked);
        SCRSDK::SetDeviceProperty(m_device_handle, &devProp);
    }
    g_capturing = false;
    return focused;
}

// Pre-focus for the capture countdown: lock S1, wait for focus, and KEEP S1 locked
// so the capture that follows within a few seconds skips its AF wait — the shutter
// fires right on the kiosk's "smile" cue instead of ~1s after it. g_capturing stays
// true while the hold is armed (keeps the keep-alive pulser off S1). The hold is
// consumed by doCapture, or auto-released by the keep-alive loop after 5s.
bool doPrefocus()
{
    std::lock_guard<std::mutex> sdklock(g_sdk);
    g_prefocusHeld = false;             // re-arm cleanly if called twice
    g_capturing = true;
    bool focused = false;
    SCRSDK::CrDeviceProperty devProp;
    std::promise<void> fp;
    std::future<void> ff = fp.get_future();
    setFocusPromise(&fp);
    if(_getDeviceProperty(m_device_handle, SCRSDK::CrDeviceProperty_S1, &devProp) == 0) {
        devProp.SetCurrentValue(SCRSDK::CrLockIndicator_Locked);
        SCRSDK::SetDeviceProperty(m_device_handle, &devProp);
    }
    if(ff.wait_for(std::chrono::milliseconds(2000)) == std::future_status::ready) focused = true;
    setFocusPromise(nullptr);
    g_prefocusExpiresMs = _nowMs() + 5000;
    g_prefocusHeld = true;              // S1 stays locked for the imminent capture
    printf("[daemon] pre-focus %s, holding S1 for capture\n", focused ? "locked" : "timed out");
    return focused;
}

// ---- exposure (admin console) ---------------------------------------------
// Read aperture / shutter speed / ISO / exposure compensation, the exposure mode,
// the camera's meter reading and whether live view shows the exposure — and set
// the first four. Values are passed through as the SDK's raw integers; the booth
// backend (backend/exposure.py) turns them into "f/2.8", "1/125", "ISO 400".
struct ExpProp { const char* name; uint32_t code; int elemSize; bool settable; };
static const ExpProp kExpProps[] = {
    {"fnumber",   SCRSDK::CrDeviceProperty_FNumber,                  2, true},
    {"shutter",   SCRSDK::CrDeviceProperty_ShutterSpeed,             4, true},
    {"iso",       SCRSDK::CrDeviceProperty_IsoSensitivity,           4, true},
    {"bias",      SCRSDK::CrDeviceProperty_ExposureBiasCompensation, 2, true},
    {"size",      SCRSDK::CrDeviceProperty_ImageSize,                2, true},
    {"quality",   SCRSDK::CrDeviceProperty_StillImageQuality,        2, true},
    {"mode",      SCRSDK::CrDeviceProperty_ExposureProgramMode,      4, false},
    {"meter",     SCRSDK::CrDeviceProperty_MeteredManualLevel,       2, false},
    {"lv_effect", SCRSDK::CrDeviceProperty_LiveViewDisplayEffect,    2, false},
};
static const int kExpPropCount = sizeof(kExpProps) / sizeof(kExpProps[0]);

// The live-view thread takes g_sdk for every frame, so a plain try_lock would
// mostly lose. Retry briefly; give up if a capture is holding the camera.
static bool lockSdkFor(std::unique_lock<std::mutex>& lk, int maxMs)
{
    for(int waited = 0; waited <= maxMs; waited += 5) {
        if(g_capturing) return false;
        if(lk.try_lock()) return true;
        std::this_thread::sleep_for(std::chrono::milliseconds(5));
    }
    return false;
}

// Candidate values of a property, read out of the SDK's packed little-endian array.
static std::vector<uint64_t> propValues(const SCRSDK::CrDeviceProperty& dp, int elemSize)
{
    std::vector<uint64_t> out;
    const CrInt8u* raw = dp.GetValues();
    CrInt32u bytes = dp.GetValueSize();
    if(!raw || elemSize <= 0) return out;
    for(CrInt32u off = 0; off + (CrInt32u)elemSize <= bytes; off += elemSize) {
        uint64_t v = 0;
        for(int b = 0; b < elemSize; ++b) v |= (uint64_t)raw[off + b] << (8 * b);
        out.push_back(v);
    }
    return out;
}

std::string exposureJson()
{
    if(!m_connected) return "{\"ok\":false,\"error\":\"camera not connected\"}";
    std::unique_lock<std::mutex> lk(g_sdk, std::defer_lock);
    if(!lockSdkFor(lk, 1500)) return "{\"ok\":false,\"busy\":true}";

    uint32_t codes[kExpPropCount];
    for(int i = 0; i < kExpPropCount; ++i) codes[i] = kExpProps[i].code;
    std::int32_t n = 0;
    SCRSDK::CrDeviceProperty* list = nullptr;
    SCRSDK::CrError err = SCRSDK::GetSelectDeviceProperties(
        m_device_handle, kExpPropCount, codes, &list, &n);
    if(err || !list) {
        if(list) SCRSDK::ReleaseDeviceProperties(m_device_handle, list);
        return "{\"ok\":false,\"error\":\"could not read the camera's settings\"}";
    }

    std::ostringstream o;
    o << "{\"ok\":true,\"props\":{";
    bool first = true;
    for(std::int32_t i = 0; i < n; ++i) {
        const ExpProp* ep = nullptr;
        for(int k = 0; k < kExpPropCount; ++k)
            if(kExpProps[k].code == list[i].GetCode()) ep = &kExpProps[k];
        if(!ep) continue;
        if(!first) o << ",";
        first = false;
        o << "\"" << ep->name << "\":{\"cur\":" << (unsigned long long)list[i].GetCurrentValue()
          << ",\"get\":" << (list[i].IsGetEnableCurrentValue() ? "true" : "false")
          << ",\"set\":" << ((ep->settable && list[i].IsSetEnableCurrentValue()) ? "true" : "false")
          << ",\"values\":[";
        if(ep->settable) {
            std::vector<uint64_t> vals = propValues(list[i], ep->elemSize);
            for(size_t v = 0; v < vals.size(); ++v)
                o << (v ? "," : "") << (unsigned long long)vals[v];
        }
        o << "]}";
    }
    o << "}}";
    SCRSDK::ReleaseDeviceProperties(m_device_handle, list);
    return o.str();
}

// Set one exposure property to one of the values the camera currently offers.
// Returns the refreshed state (same shape as exposureJson) or an error object.
std::string setExposure(const std::string& name, uint64_t value)
{
    const ExpProp* ep = nullptr;
    for(int k = 0; k < kExpPropCount; ++k)
        if(name == kExpProps[k].name && kExpProps[k].settable) ep = &kExpProps[k];
    if(!ep) return "{\"ok\":false,\"error\":\"unknown setting\"}";
    if(!m_connected) return "{\"ok\":false,\"error\":\"camera not connected\"}";
    // The A7R IV reports a setting as not changeable for a moment after a shot
    // (measured: a change sent 0.6 s after a capture is refused), so a refusal is
    // retried for a few seconds before it is reported.
    for(int attempt = 0; ; ++attempt) {
        std::unique_lock<std::mutex> lk(g_sdk, std::defer_lock);
        if(!lockSdkFor(lk, 1500)) return "{\"ok\":false,\"busy\":true}";

        uint32_t code = ep->code;
        std::int32_t n = 0;
        SCRSDK::CrDeviceProperty* list = nullptr;
        SCRSDK::CrError err = SCRSDK::GetSelectDeviceProperties(m_device_handle, 1, &code, &list, &n);
        if(err || !list || n < 1) {
            if(list) SCRSDK::ReleaseDeviceProperties(m_device_handle, list);
            return "{\"ok\":false,\"error\":\"could not read that setting\"}";
        }
        const char* problem = nullptr;
        bool retry = false;
        if(!list[0].IsSetEnableCurrentValue()) {
            // e.g. shutter speed with the mode dial on A, or anything on Auto
            problem = "the camera's current mode does not allow changing this";
            retry = attempt < 5;
        } else {
            std::vector<uint64_t> vals = propValues(list[0], ep->elemSize);
            bool offered = false;
            for(uint64_t v : vals) if(v == value) offered = true;
            if(!offered) problem = "not a value the camera offers right now";
        }
        if(!problem) {
            list[0].SetCurrentValue(value);
            err = SCRSDK::SetDeviceProperty(m_device_handle, &list[0]);
            if(err) problem = "the camera rejected the change";
        }
        SCRSDK::ReleaseDeviceProperties(m_device_handle, list);
        if(!problem) {
            printf("[daemon] exposure: %s -> %llu\n", ep->name, (unsigned long long)value);
            break;
        }
        if(!retry) return std::string("{\"ok\":false,\"error\":\"") + problem + "\"}";
        lk.unlock();
        std::this_thread::sleep_for(std::chrono::milliseconds(600));
    }
    // The camera applies a change asynchronously and the SDK's copy of the property
    // lags by up to a second (measured on the A7R IV), so wait until it reads back
    // before reporting — otherwise the admin page would show the old value.
    for(int i = 0; i < 12; ++i) {
        std::this_thread::sleep_for(std::chrono::milliseconds(200));
        std::unique_lock<std::mutex> lk(g_sdk, std::defer_lock);
        if(!lockSdkFor(lk, 300)) continue;
        SCRSDK::CrDeviceProperty dp;
        if(_getDeviceProperty(m_device_handle, ep->code, &dp) == 0 && dp.GetCurrentValue() == value)
            break;
    }
    return exposureJson();
}

// ---- every property the camera reports (diagnostics, local only) -----------
// Used to find out which settings this body exposes through the SDK and to try
// them one at a time when tuning capture latency. Values are raw SDK integers.
static int dataTypeSize(uint32_t type)
{
    switch(type & 0x000F) { case 1: return 1; case 2: return 2; case 3: return 4; case 4: return 8; }
    return 0;
}

std::string allPropsJson()
{
    if(!m_connected) return "{\"ok\":false,\"error\":\"camera not connected\"}";
    std::unique_lock<std::mutex> lk(g_sdk, std::defer_lock);
    if(!lockSdkFor(lk, 1500)) return "{\"ok\":false,\"busy\":true}";
    std::int32_t n = 0;
    SCRSDK::CrDeviceProperty* list = nullptr;
    SCRSDK::CrError err = SCRSDK::GetDeviceProperties(m_device_handle, &list, &n);
    if(err || !list) {
        if(list) SCRSDK::ReleaseDeviceProperties(m_device_handle, list);
        return "{\"ok\":false,\"error\":\"could not read the camera's settings\"}";
    }
    std::ostringstream o;
    o << "{\"ok\":true,\"sdk_version\":" << (unsigned long)SCRSDK::GetSDKVersion() << ",\"props\":[";
    for(std::int32_t i = 0; i < n; ++i) {
        uint32_t type = (uint32_t)list[i].GetValueType();
        int sz = dataTypeSize(type);
        o << (i ? "," : "") << "{\"code\":" << (unsigned long)list[i].GetCode()
          << ",\"type\":" << type
          << ",\"cur\":" << (unsigned long long)list[i].GetCurrentValue()
          << ",\"get\":" << (list[i].IsGetEnableCurrentValue() ? "true" : "false")
          << ",\"set\":" << (list[i].IsSetEnableCurrentValue() ? "true" : "false")
          << ",\"values\":[";
        if(sz > 0) {
            std::vector<uint64_t> vals = propValues(list[i], sz);
            for(size_t v = 0; v < vals.size() && v < 256; ++v)
                o << (v ? "," : "") << (unsigned long long)vals[v];
        }
        o << "]}";
    }
    o << "]}";
    SCRSDK::ReleaseDeviceProperties(m_device_handle, list);
    return o.str();
}

// Set any property by its SDK code — only to a value the camera lists (when it
// lists any) and only when the camera says the property is settable right now.
std::string setAnyProp(uint32_t code, uint64_t value)
{
    if(!m_connected) return "{\"ok\":false,\"error\":\"camera not connected\"}";
    {
        std::unique_lock<std::mutex> lk(g_sdk, std::defer_lock);
        if(!lockSdkFor(lk, 1500)) return "{\"ok\":false,\"busy\":true}";
        std::int32_t n = 0;
        SCRSDK::CrDeviceProperty* list = nullptr;
        SCRSDK::CrError err = SCRSDK::GetSelectDeviceProperties(m_device_handle, 1, &code, &list, &n);
        if(err || !list || n < 1) {
            if(list) SCRSDK::ReleaseDeviceProperties(m_device_handle, list);
            return "{\"ok\":false,\"error\":\"the camera does not report that property\"}";
        }
        const char* problem = nullptr;
        if(!list[0].IsSetEnableCurrentValue()) {
            problem = "not settable right now";
        } else {
            int sz = dataTypeSize((uint32_t)list[0].GetValueType());
            std::vector<uint64_t> vals = propValues(list[0], sz);
            bool offered = vals.empty();
            for(uint64_t v : vals) if(v == value) offered = true;
            if(!offered) problem = "not a value the camera offers";
        }
        if(!problem) {
            list[0].SetCurrentValue(value);
            err = SCRSDK::SetDeviceProperty(m_device_handle, &list[0]);
            if(err) problem = "the camera rejected the change";
        }
        SCRSDK::ReleaseDeviceProperties(m_device_handle, list);
        if(problem) return std::string("{\"ok\":false,\"error\":\"") + problem + "\"}";
        printf("[daemon] property 0x%x -> %llu\n", code, (unsigned long long)value);
    }
    uint64_t cur = 0;
    for(int i = 0; i < 12; ++i) {                    // the SDK's copy lags the camera
        std::this_thread::sleep_for(std::chrono::milliseconds(200));
        std::unique_lock<std::mutex> lk(g_sdk, std::defer_lock);
        if(!lockSdkFor(lk, 300)) continue;
        SCRSDK::CrDeviceProperty dp;
        if(_getDeviceProperty(m_device_handle, code, &dp) == 0) {
            cur = dp.GetCurrentValue();
            if(cur == value) break;
        }
    }
    std::ostringstream o;
    o << "{\"ok\":" << (cur == value ? "true" : "false") << ",\"cur\":" << (unsigned long long)cur << "}";
    return o.str();
}

static bool isLocal(const httplib::Request& req)
{
    return req.remote_addr == "127.0.0.1" || req.remote_addr == "::1";
}

void handle_request(const httplib::Request& req, httplib::Response& res)
{
    res.set_chunked_content_provider(
        "multipart/x-mixed-replace; boundary=frame", streamLiveview
    );
}

void server_thread(httplib::Server& svr)
{
    svr.Get("/", handle_request);                 // MJPEG live view
    svr.Get("/capture", [](const httplib::Request& req, httplib::Response& res) {
        std::string f;
        CapTiming tm;
        tm.req = _nowUs();
        bool ok = doCapture(f, tm);
        // Milliseconds since the request arrived; -1 = that stage did not happen.
        auto ms = [&tm](long long t) { return t ? (double)(t - tm.req) / 1000.0 : -1.0; };
        char timing[320];
        snprintf(timing, sizeof(timing),
                 "{\"lock_ms\":%.1f,\"af_ms\":%.1f,\"s2_down_ms\":%.1f,\"s2_ack_ms\":%.1f,"
                 "\"download_ms\":%.1f,\"ready_ms\":%.1f,\"prefocus\":%s,\"s2_err\":%d}",
                 ms(tm.locked), ms(tm.af), ms(tm.s2down), ms(tm.s2ack), ms(tm.dl),
                 ms(tm.ready), tm.prefocus ? "true" : "false", tm.s2err);
        // The id comes from the backend only to tie this log line to its record;
        // keep it to characters that are safe to print.
        std::string id = req.has_param("id") ? req.get_param_value("id") : "-";
        if(id.size() > 80) id.resize(80);
        for(char& c : id)
            if(!(isalnum((unsigned char)c) || c == '_' || c == '-')) c = '_';
        printf("[perf] id=%s ok=%d timing=%s\n", id.c_str(), ok ? 1 : 0, timing);
        // escape backslashes for JSON (Windows paths); Linux paths are clean
        res.set_content(std::string("{\"ok\":") + (ok ? "true" : "false") +
                        ",\"file\":\"" + f + "\",\"timing\":" + timing + "}",
                        "application/json");
    });
    svr.Get("/focus", [](const httplib::Request&, httplib::Response& res) {
        bool ok = doFocus();
        res.set_content(std::string("{\"ok\":") + (ok ? "true" : "false") + "}", "application/json");
    });
    svr.Get("/prefocus", [](const httplib::Request&, httplib::Response& res) {
        bool ok = doPrefocus();
        res.set_content(std::string("{\"ok\":") + (ok ? "true" : "false") + "}", "application/json");
    });
    svr.Get("/exposure", [](const httplib::Request&, httplib::Response& res) {
        res.set_content(exposureJson(), "application/json");
    });
    svr.Get("/exposure/set", [](const httplib::Request& req, httplib::Response& res) {
        if(!req.has_param("prop") || !req.has_param("value")) {
            res.set_content("{\"ok\":false,\"error\":\"prop and value are required\"}", "application/json");
            return;
        }
        uint64_t value = 0;
        try { value = std::stoull(req.get_param_value("value")); }
        catch(const std::exception&) {
            res.set_content("{\"ok\":false,\"error\":\"value must be a number\"}", "application/json");
            return;
        }
        res.set_content(setExposure(req.get_param_value("prop"), value), "application/json");
    });
    // Diagnostics: this machine only (the daemon's port is reachable on the LAN).
    svr.Get("/props", [](const httplib::Request& req, httplib::Response& res) {
        if(!isLocal(req)) { res.status = 403; return; }
        res.set_content(allPropsJson(), "application/json");
    });
    svr.Get("/prop/set", [](const httplib::Request& req, httplib::Response& res) {
        if(!isLocal(req)) { res.status = 403; return; }
        try {
            uint32_t code = (uint32_t)std::stoul(req.get_param_value("code"), nullptr, 0);
            uint64_t value = std::stoull(req.get_param_value("value"), nullptr, 0);
            res.set_content(setAnyProp(code, value), "application/json");
        } catch(const std::exception&) {
            res.set_content("{\"ok\":false,\"error\":\"code and value must be numbers\"}", "application/json");
        }
    });
    svr.Get("/status", [](const httplib::Request&, httplib::Response& res) {
        res.set_content(std::string("{\"connected\":") + (m_connected ? "true" : "false") +
                        ",\"capturing\":" + (g_capturing ? "true" : "false") + "}",
                        "application/json");
    });
    std::cout << "[cameraDaemon] http on 0.0.0.0:8080  (/ = live view, /capture = shoot)\n";
    svr.listen("0.0.0.0", 8080);
    running = false;
}

std::vector<std::string> _split(std::string inputLine, char delimiter)
{
    std::vector<std::string> strArray;
    if (inputLine.empty()) return strArray;

    std::string tmp;
    std::stringstream ss{inputLine};
    while (getline(ss, tmp, delimiter)) {
        strArray.push_back(tmp);
    }
    return strArray;
}

int main(void)
{
    // Unbuffered output so logs appear live under systemd (stdout to a pipe is
    // block-buffered by default, which hides "Connected"/status until the process exits).
    setvbuf(stdout, nullptr, _IONBF, 0);
    std::cout.setf(std::ios::unitbuf);

    int result = -1;
    SCRSDK::CrError err = SCRSDK::CrError_None;
    SCRSDK::ICrEnumCameraObjectInfo* enumCameraObjectInfo = nullptr;
    SCRSDK::ICrCameraObjectInfo* objInfo = nullptr;
    DeviceCallback deviceCallback;
    httplib::Server svr;
    std::thread* serverThread = nullptr;

  #if defined(__APPLE__)
    #define MAC_MAX_PATH 255
    char pathBuf[MAC_MAX_PATH] = {0};
    if(NULL == getcwd(pathBuf, sizeof(pathBuf) - 1)) return 1;
    CrString path = pathBuf;
  #else
    CrString path = fs::current_path().native();
  #endif

    std::signal(SIGINT, _onsig);
    std::signal(SIGTERM, _onsig);

    bool boolRet = SCRSDK::Init();
    if(!boolRet) GotoError("", 0);

    // enumeration — USB first, with an optional Wi-Fi/network fallback
    {
        uint32_t count = 0;
        uint32_t index = 1;

        err = SCRSDK::EnumCameraObjects(&enumCameraObjectInfo, 3/*timeInSec*/);
        if(err || !enumCameraObjectInfo) {
            enumCameraObjectInfo = nullptr;
            // Wi-Fi/network fallback: with the camera in "PC Remote > Wi-Fi" mode and
            // joined to a network this host can reach (normally the booth's own
            // hotspot), BOOTH_CAMERA_IP (+ BOOTH_CAMERA_MAC) let the daemon connect
            // over the network when nothing enumerates on USB (dead cable/port).
            const char* envIp  = std::getenv("BOOTH_CAMERA_IP");
            const char* envMac = std::getenv("BOOTH_CAMERA_MAC");
            if(!envIp || !*envIp) GotoError("no camera", err);
            {
                unsigned char mac[6] = {0, 0, 0, 0, 0, 0};
                unsigned int b[6] = {0, 0, 0, 0, 0, 0};
                if(envMac && 6 == std::sscanf(envMac, "%x:%x:%x:%x:%x:%x",
                                              &b[0], &b[1], &b[2], &b[3], &b[4], &b[5])) {
                    for(int i = 0; i < 6; ++i) mac[i] = (unsigned char)b[i];
                }
                std::cout << "[cameraDaemon] no USB camera - trying Wi-Fi fallback at "
                          << envIp << "\n";
                err = SCRSDK::CreateCameraObjectInfoEthernetConnection(
                    &objInfo, SCRSDK::CrCameraDeviceModel_ILCE_7RM4A,
                    (CrInt32u)inet_addr(envIp), mac, 0 /*this body has no SSH auth*/);
            }
            if(err || !objInfo) GotoError("no camera (Wi-Fi fallback failed too)", err);
        } else {
            count = enumCameraObjectInfo->GetCount();
            if(count >= 2) {
                for (uint32_t i = 0; i < count; ++i) {
                    auto* info = enumCameraObjectInfo->GetCameraObjectInfo(i);
                    CrCout << '[' << i + 1 << "] " << _getModelId(info) << "\n";
                }

                std::string inputLine;
                std::cout << "select camera:"; std::getline(std::cin, inputLine);
                try { index = stoi(inputLine); } catch(const std::exception&) { GotoError("", 0); }
                if(index < 1 || index > count) GotoError("", 0);
            }
            objInfo = (SCRSDK::ICrCameraObjectInfo*)enumCameraObjectInfo->GetCameraObjectInfo(index - 1);
        }
        m_modelId = _getModelId(objInfo);
    }

    // connect
    {
        std::string  fingerprint = "";
        std::string  userId = "";
        std::string  userPassword = "";
        std::promise<void> eventPromise;
        std::future<void> eventFuture = eventPromise.get_future();

        if (objInfo->GetSSHsupport() == SCRSDK::CrSSHsupport_ON) {
            err = _getIdPassword(objInfo, fingerprint, userId, userPassword); if(err) goto Error;
        }

        setEventPromise(&eventPromise);
        // Reconnect OFF: on a connect failure the process exits cleanly (and systemd
        // restarts it) instead of getting stuck in an un-killable SDK reconnect loop.
        err = SCRSDK::Connect(objInfo, &deviceCallback, &m_device_handle,
            SCRSDK::CrSdkControlMode_Remote,
            SCRSDK::CrReconnecting_OFF,
            userId.c_str(), userPassword.c_str(), fingerprint.c_str(), (uint32_t)fingerprint.size());
        if(err) GotoError("", err);

        // Bounded connect wait so a stranded/unresponsive camera never hangs the
        // service forever (which made it un-killable and stranded the session).
        std::future_status st = eventFuture.wait_for(std::chrono::milliseconds(15000));
        if(st != std::future_status::ready) {
            PrintError("connect timeout", 0);
            SCRSDK::Disconnect(m_device_handle);   // tear down the half-open session
            std::this_thread::sleep_for(std::chrono::milliseconds(500));
            GotoError("", 0);
        }
        try{
            eventFuture.get();
        } catch(const std::exception&) GotoError("", 0);
    }

    // download captured stills into BOOTH_CAPTURE_DIR (default /opt/photobooth/data/incoming)
    // as booth*.JPG. Must match settings.camera.capture_output_dir on the Python side.
    {
        const char* capdir = getenv("BOOTH_CAPTURE_DIR");
        CrString save = capdir && *capdir ? CrString(capdir) : CRSTR("/opt/photobooth/data/incoming");
        fs::create_directories(save);
        err = SCRSDK::SetSaveInfo(m_device_handle, const_cast<CrChar*>(save.data()),
                                  const_cast<CrChar*>(CRSTR("booth")), -1/*startNo*/);
        if(err) GotoError("SetSaveInfo", err);
    }

    std::this_thread::sleep_for(std::chrono::milliseconds(1500));  // let properties load

    // route stills to the host PC + small transfer size (full-res can drop the USB link)
    _setDeviceProperty(m_device_handle, SCRSDK::CrDeviceProperty_StillImageStoreDestination,
                       SCRSDK::CrStillImageStoreDestination_HostPC);
    _setDeviceProperty(m_device_handle, SCRSDK::CrDeviceProperty_Still_Image_Trans_Size,
                       SCRSDK::CrPropertyStillImageTransSize_SmallSize);

    std::cout << "usage:\n";
    std::cout << "   p <1(Main),2(httpLV)>  - set live view protocol\n";
    std::cout << "   l                      - get live view\n";
    std::cout << "   t                      - turn On OSD image\n";
    std::cout << "   o                      - get OSD image\n";
    std::cout << "   s <0(liveview),1(osd)> - streaming liveview/osd\n";
    std::cout << "   k <1(U),2(D),3(L),4(R),5(Ent),6(Menu) - send key\n";
    std::cout << "To exit, please enter 'q'.\n";

    // Non-interactive service: auto-start the MJPEG live-view stream and run until signalled.
    lvType = 0; // 0 = liveview, 1 = OSD
    if(!serverThread) serverThread = new std::thread(server_thread, std::ref(svr));
    std::cout << "[liveviewServer] streaming MJPEG on http://0.0.0.0:8080  (SIGTERM to stop)\n";
    if(const char* ka = getenv("BOOTH_KEEPALIVE_SEC")) g_keepaliveMs = atoi(ka) * 1000;
    if(!keepAliveThread) keepAliveThread = new std::thread(keep_alive_loop);
    std::cout << "[keepAlive] camera wake pulse every " << (g_keepaliveMs/1000)
              << "s (0 = off)\n";
    while(!g_stop) std::this_thread::sleep_for(std::chrono::milliseconds(200));

    result = 0;
Error:
    if(keepAliveThread) {
        keepAliveThread->join();   // exits on g_stop
        delete keepAliveThread;
        keepAliveThread = nullptr;
    }
    if(serverThread) {
        svr.stop();
        // yield instead of a busy-spin (which pinned a core at 100% during shutdown)
        while(running) std::this_thread::sleep_for(std::chrono::milliseconds(10));
        serverThread->join();
    }
    if(enumCameraObjectInfo) enumCameraObjectInfo->Release();
    else if(objInfo) objInfo->Release();   // Wi-Fi fallback objInfo is standalone

    if(m_connected) {
        std::promise<void> eventPromise;
        std::future<void> eventFuture = eventPromise.get_future();
        setEventPromise(&eventPromise);
        SCRSDK::Disconnect(m_device_handle);
        eventFuture.wait_for(std::chrono::milliseconds(3000));
    }
    if(m_device_handle) SCRSDK::ReleaseDevice(m_device_handle);
    SCRSDK::Release();

    return result;
}
