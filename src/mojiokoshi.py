import sounddevice as sd
from audio_device import create_aggregate_device
import numpy as np
import librosa
import threading
import queue
import os
import re
import time
import datetime  
import soundfile as sf 


from laughter import LaughterDetector, laugh_before, HALLUCINATION_PHRASES, _PUNCTUATION
from marks import mark_line, split_at_marks


# ----- 設定項目 -----
RECORD_SEC = 1            # 1秒ごとの分割録音 (シーン切り替え・停止の区切り精度)
BUFFER_SEC = 60           # 60秒分貯まったらキューに送る
SAMPLE_RATE = 48000       # 録音時サンプルレート
TARGET_SR = 16000         # Whisper用サンプルレート
NUM_CHANNEL = None        # None なら録音開始時に SD_DEVICE の入力チャンネル数を自動で使う
VIRTUAL_CHANNELS = 2      # SD_DEVICE (集約デバイス) の最後の何chが Mac の音 (BlackHole) か。残りはマイク
VOLUME = 1.3
MODEL_REPO = "mlx-community/whisper-large-v3-mlx"  # mlx-whisper のモデル (Hugging Face)。初回だけダウンロードされる
USB_MIC_NAME = "UGREEN USB MIC-CM769"
BUILTIN_MIC_NAME = "MacBook Airのマイク"
BLACKHOLE_NAME = "BlackHole 2ch"
SD_DEVICE = "mojiokoshi"  # spot検索、オーディオデバイスの設定から変更可能
LANGUAGE = "ja"           # Whisperの言語設定（例: "ja"、"en"）

# Whisper が同じ語句を延々と繰り返す暴走 (例: 結構結構結構…)。1〜20文字の語句が4回以上続いたら1回にまとめる
_REPEAT_RE = re.compile(r"(.{1,20}?)(?:\s*\1){3,}", re.DOTALL)


def collapse_repeats(text):
    """同じ語句が4回以上続いている部分を1回にまとめる。数字だけの繰り返し (10000 など) はそのまま"""
    def repl(m):
        return m.group(0) if m.group(1).strip().isdigit() else m.group(1)
    return _REPEAT_RE.sub(repl, text)


def clean_transcription(result):
    """
    Whisper の結果から、無音の幻の文を除いたテキストを返す。
    区間 (segment) ごとに見て、テキストが HALLUCINATION_PHRASES だけの区間を捨てる。
    """
    segments = result.get("segments")
    if segments is None:
        segments = [{"text": result.get("text", "")}]
    kept = []
    for seg in segments:
        text = seg.get("text", "")
        if text.strip(_PUNCTUATION) in HALLUCINATION_PHRASES:
            continue
        kept.append(text)
    return collapse_repeats("".join(kept)).strip()


def transcription_pieces(result, marks):
    """Whisper の結果を、印の所で分けた文章と印の行の並びにする。marks は [(秒, 印の行), ...]"""
    segments = result.get("segments")
    if not marks or not segments:
        return [clean_transcription(result)] + [line for _, line in marks]
    pieces = []
    for part, line in split_at_marks(segments, marks):
        pieces.append(clean_transcription({"segments": part}))
        if line:
            pieces.append(line)
    return pieces


def split_mic_virtual(data):
    """
    (フレーム, チャンネル) の音声を (マイク, Mac の音) の2本のモノラルに分ける。
    最後の VIRTUAL_CHANNELS ch が Mac の音、その前がマイク。チャンネルが足りなければ全部マイク扱い。
    """
    if data.ndim == 1:
        return data, np.zeros_like(data)
    n = data.shape[1]
    if n > VIRTUAL_CHANNELS:
        return data[:, :n - VIRTUAL_CHANNELS].mean(axis=1), data[:, n - VIRTUAL_CHANNELS:].mean(axis=1)
    return data.mean(axis=1), np.zeros(data.shape[0], dtype=data.dtype)


def to_whisper_mono(data):
    """Whisper に渡すモノラル。全チャンネルの平均だと無音のチャンネルで声が小さくなるので、マイクと Mac の音を足す"""
    mic, virtual = split_mic_virtual(data)
    return np.clip(mic + virtual, -1.0, 1.0)


class MlxWhisperModel:
    """mlx-whisper (Apple Silicon の GPU) で文字起こしする"""

    def __init__(self, repo):
        import mlx_whisper  # MLX の読み込みも重いので、ここで import する
        self._mlx_whisper = mlx_whisper
        self.repo = repo
        # mlx-whisper は最初の文字起こしでモデルを読み込むので、1秒の無音で一度動かしておく
        self.transcribe(np.zeros(TARGET_SR, dtype=np.float32))

    def transcribe(self, audio, language=None):
        # 前の区間の文章をヒントにすると、繰り返しの暴走が次の区間にも続きやすいので使わない
        return self._mlx_whisper.transcribe(audio, path_or_hf_repo=self.repo, language=language,
                                            condition_on_previous_text=False)


def load_model():
    return MlxWhisperModel(MODEL_REPO)


def detect_input_channels():
    """SD_DEVICE の入力チャンネル数 (マイクを付け替えると集約デバイスのチャンネル数が変わる)"""
    if NUM_CHANNEL is not None:
        return NUM_CHANNEL
    return int(sd.query_devices(SD_DEVICE, "input")["max_input_channels"])


class MojiOkoshi:
    def __init__(self):
        # Whisper の読み込みは時間がかかるので裏で行い、その間も録音できるようにする
        self.model = None
        self.model_error = None
        self.model_ready = threading.Event()  # 読み込みが終わったら (成功・失敗とも) セット
        # モデル読み込み前に停止したとき、残りの音声を文字起こしせずに捨てるための合図
        self.skip_transcription = threading.Event()
        self.last_stop_skipped = False
        self.last_wav_path = None
        threading.Thread(target=self._load_model, daemon=True).start()

        # キューの中身は (シーン名, 音声データ, 印) か、終了の合図の None。
        # 印は [(音声の先頭からの秒, 印の行), ...]。印だけで音声が無いときは音声データが None
        self.audio_queue = queue.Queue()
        self.text_results = []
        self.stop_flag = threading.Event()
        self.thread = None
        self.stream = None
        self.aggregate_device = None
        self.mic_kind = None
        self.is_running = False
        self.is_paused = False  # pause() で録音だけ止めている (文字起こしは続く)
        self.wav_paths = []     # この録音で保存した WAV (再開するたびに増える)
        self.current_scene = "default"
        self.scene_transcriptions = {}
        self.scene_laugh_before = {}
        self.laughter_detector = LaughterDetector()
        self.transcription_lock = threading.Lock()
        # partial_audio_buffer と current_scene を録音コールバックと他スレッドで共有するためのロック
        self.buffer_lock = threading.Lock()
        self.scenes = {}
        
        # WAV保存用
        self.voice_log_dir = os.path.join("log", "voice")
        os.makedirs(self.voice_log_dir, exist_ok=True)
        self.wav_writer = None
        self.current_wav_path = None
        
        # 即時テキスト保存用
        self.other_log_dir = os.path.join("log", "scenario_log", "other")
        os.makedirs(self.other_log_dir, exist_ok=True)
        self.current_text_log_path = None
        
        self.partial_audio_buffer = []
        self.pending_marks = []    # バッファの音声に付いた印 [(先頭からのフレーム数, 印の行), ...]
        self.last_block_at = None  # 最後に音声が届いた時刻 (time.monotonic)
        self.blocksize = int(RECORD_SEC * SAMPLE_RATE) # 48k
        self.buffer_target_size = int(BUFFER_SEC * SAMPLE_RATE) # 10秒分 (48k)
        
        self.processing_progress = {
            'total_items': 0,
            'processed_items': 0,
            'current_stage': 'idle'
        }


    def _load_model(self):
        try:
            print(f"Whisperモデル({MODEL_REPO})を裏で読み込み中...")
            self.model = load_model()
            print("モデル読み込み完了")
            try:
                self.laughter_detector.prepare()
            except Exception as e:
                print(f"笑い検出モデルの準備に失敗しました: {e}")
        except Exception as e:
            self.model_error = str(e)
            print(f"モデル読み込みエラー: {e}")
        finally:
            self.model_ready.set()

    def _wait_for_model(self):
        """モデルの準備ができたら True。読み込み失敗、または停止で文字起こしを諦めたら False。"""
        while True:
            if self.skip_transcription.is_set():
                return False
            if self.model_ready.wait(0.2):
                return self.model is not None

    def audio_callback(self, indata, frames, time_info, status):
        if self.stop_flag.is_set():
            return
        if status:
            print(f"audio_callback status: {status}")
            
        # --- WAV はマイク (左) と Mac の音 (右) の 2ch / 16kHz で保存 ---
        try:
            if self.wav_writer:
                mic, virtual = split_mic_virtual(indata)
                resampled = librosa.resample(np.stack((mic, virtual)), orig_sr=SAMPLE_RATE, target_sr=TARGET_SR)
                self.wav_writer.write(resampled.T)
                
        except Exception as e:
            print(f"WAVファイルへの書き込みエラー: {e}")
            
        # 処理キューには 48kHz / 全チャンネルのデータをそのまま渡す
        with self.buffer_lock:
            self.partial_audio_buffer.append(indata.copy())
            self.last_block_at = time.monotonic()
            total_frames = sum(data.shape[0] for data in self.partial_audio_buffer)
            if total_frames >= self.buffer_target_size:
                self._flush_buffer_locked()
                print(f"{BUFFER_SEC}秒分のブロックをキューに追加 - 現在のキューサイズ: {self.audio_queue.qsize()}")

    def _flush_buffer_locked(self):
        """
        バッファの音声を、録音した時点のシーン名を付けてキューに送る。
        buffer_lock を持った状態で呼ぶこと。
        """
        if not self.partial_audio_buffer and not self.pending_marks:
            return
        combined_data = np.concatenate(self.partial_audio_buffer, axis=0) if self.partial_audio_buffer else None
        frames = 0 if combined_data is None else combined_data.shape[0]
        marks = [(min(at, frames) / SAMPLE_RATE, line) for at, line in self.pending_marks]
        self.audio_queue.put((self.current_scene, combined_data, marks))
        self.partial_audio_buffer = []
        self.pending_marks = []

    def add_mark(self, elapsed):
        """
        今の位置に印を付ける (elapsed は txt に書く録音時間)。録音中でなければ何もせず False。
        言葉の途中で切れないように音声は区切らず、文字起こしのあとで近い文の切れ目に入れる。
        """
        with self.buffer_lock:
            if not self.is_running:
                return False
            frames = sum(data.shape[0] for data in self.partial_audio_buffer)
            if self.last_block_at is not None:  # 音声は RECORD_SEC ごとに届くので、まだ届いていない分を足す
                frames += int(min(time.monotonic() - self.last_block_at, RECORD_SEC) * SAMPLE_RATE)
            self.pending_marks.append((frames, mark_line(elapsed)))
        return True

    def _add_pieces(self, pieces, scene_name):
        for text in pieces:
            if text:  # 無音などで何も残らなかったら追加しない
                self.text_results.append(text)
                self.add_transcription(text, scene_name)

    def transcribe_worker(self):
        """キューの音声を順番に文字起こしする。終了の合図 (None) は stop() が最後に入れる。"""
        processed_index = 0
        while True:
            item = self.audio_queue.get()
            if item is None:
                print("文字起こしスレッドを終了しました。")
                break

            scene_name, data, marks = item # data は 48kHz / 3ch
            if not self._wait_for_model():
                # 文字起こしはしないが、WAV を聞き直すときのために印の時刻は即時ログに残す
                for _, line in marks:
                    self._append_text_log(line + "\n")
                continue
            if data is None:
                self._add_pieces([line for _, line in marks], scene_name)
                continue
            processed_index += 1
            total_queue = processed_index + self.audio_queue.qsize()
            self.update_progress('transcribing', processed_index - 1, total_queue)
            print(f"処理開始 ({processed_index} / {total_queue}) [シーン: {scene_name}]")
            result = None
            try:
                # モノラル化 (マイク + Mac の音)
                mono = to_whisper_mono(data)

                if mono.size == 0:
                    pieces = ["[音声なし]"] + [line for _, line in marks]
                else:
                    # リサンプリング (48kHz -> 16kHz)
                    resampled = librosa.resample(mono, orig_sr=SAMPLE_RATE, target_sr=TARGET_SR)
                    resampled = np.clip(resampled * VOLUME, -1.0, 1.0)

                    # Whisperで文字起こし
                    result = self.model.transcribe(resampled, language=LANGUAGE)
                    pieces = transcription_pieces(result, marks)
                    print("\n".join(pieces))
            except Exception as e:
                pieces = [f"[文字起こしエラー: {str(e)[:50]}...]"] + [line for _, line in marks]
                print(pieces[0])

            self._add_pieces(pieces, scene_name)
            if result is not None and result.get("segments"):
                try:
                    mic, _ = split_mic_virtual(data)
                    mic16k = librosa.resample(mic, orig_sr=SAMPLE_RATE, target_sr=TARGET_SR)
                    laughs = self.laughter_detector.detect(mic16k)
                    before = laugh_before(result["segments"], laughs)
                    with self.transcription_lock:
                        saved = self.scene_laugh_before.setdefault(scene_name, [])
                        saved.extend(line for line in before if line not in saved)
                except Exception as e:
                    print(f"笑い検出エラー: {e}")
            self.update_progress('transcribing', processed_index, processed_index + self.audio_queue.qsize())
            print(f"処理完了 ({processed_index} / {total_queue})")

    def start(self):
        if self.is_running or self.is_paused:
            print("⚠️ すでに録音中です。")
            return

        # 前回の録音の状態をリセット
        self.stop_flag.clear()
        self.skip_transcription.clear()
        self.audio_queue = queue.Queue()
        with self.buffer_lock:
            self.partial_audio_buffer = []
            self.pending_marks = []
        self.update_progress('idle', 0, 0)
        self.wav_paths = []
        self.last_wav_path = None

        # --- 即時テキストログファイルの設定 (一時停止・再開しても同じファイルに書き続ける) ---
        timestamp_str = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        try:
            self.current_text_log_path = os.path.join(self.other_log_dir, timestamp_str + ".txt")
            with open(self.current_text_log_path, "w", encoding="utf-8") as f:
                f.write(f"--- 録音開始: {timestamp_str} ---\n")
            print(f"即時ログを {self.current_text_log_path} に保存開始...")
        except Exception as e:
            print(f"即時ログファイルの作成に失敗しました: {e}")
            self.current_text_log_path = None

        # ストリームより先にワーカーを起動しておく
        self.thread = threading.Thread(target=self.transcribe_worker, daemon=True)
        self.thread.start()
        try:
            self._open_input()
        except Exception:
            self.audio_queue.put(None)
            self.thread.join()
            self.thread = None
            self.current_text_log_path = None
            raise

    def _open_input(self):
        """新しい WAV ファイルを作って録音ストリームを開始する (start と resume で使う)"""
        try:
            self.mic_kind = None
            try:
                self.aggregate_device = create_aggregate_device(
                    sd, USB_MIC_NAME, BUILTIN_MIC_NAME, BLACKHOLE_NAME)
                device = self.aggregate_device.input_index
                channels = self.aggregate_device.channels
                self.mic_kind = self.aggregate_device.mic_kind
            except Exception as e:
                print(f"マイクの自動設定に失敗しました。従来の {SD_DEVICE} を使います: {e}")
                device = SD_DEVICE
                channels = detect_input_channels()
            sd.default.device = device
            sd.default.samplerate = SAMPLE_RATE # 48000
            sd.default.channels = channels
            mic_ch = channels - VIRTUAL_CHANNELS if channels > VIRTUAL_CHANNELS else channels
            virtual_ch = channels - mic_ch
            print(f"入力: {self.mic_kind or SD_DEVICE} {channels}ch (マイク {mic_ch}ch + Mac の音 {virtual_ch}ch)")

            # --- WAVファイルの設定 (16kHz / 2ch)。再開したときは別のファイルになる ---
            try:
                timestamp_str = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
                self.current_wav_path = os.path.join(self.voice_log_dir, timestamp_str + ".wav")
                n = 1
                while os.path.exists(self.current_wav_path):  # すぐ再開して同じ時刻になっても上書きしない
                    self.current_wav_path = os.path.join(self.voice_log_dir, f"{timestamp_str}_{n}.wav")
                    n += 1
                self.wav_writer = sf.SoundFile(
                    self.current_wav_path,
                    mode='w',
                    samplerate=TARGET_SR, # 16000
                    channels=2            # 2チャンネル (Mic, Virtual Mono)
                )
                print(f"録音データを {self.current_wav_path} に (2ch, 16kHzで) 保存開始...")
            except Exception as e:
                print(f"録音ファイルの作成に失敗しました: {e}")
                self.wav_writer = None
                self.current_wav_path = None

            blocksize = int(RECORD_SEC * SAMPLE_RATE) # 48000Hz基準
            self.stream = sd.InputStream(callback=self.audio_callback, blocksize=blocksize)
            self.last_block_at = time.monotonic()
            self.stream.start()
            self.is_running = True
            print(f"{RECORD_SEC}秒間隔で録音開始...")
        except Exception as e:
            print(f"録音開始エラー: {e}")
            if self.stream is not None:
                try:
                    self.stream.close()
                except Exception:
                    pass
                self.stream = None
            self._destroy_aggregate()
            if self.wav_writer:
                self.wav_writer.close()
                self.wav_writer = None
            self.current_wav_path = None
            raise

    def _destroy_aggregate(self):
        self.mic_kind = None
        if self.aggregate_device is not None:
            try:
                self.aggregate_device.destroy()
                self.aggregate_device = None
            except Exception as e:
                print(f"集約デバイスの破棄に失敗しました: {e}")

    def _append_text_log(self, line):
        if self.current_text_log_path:
            try:
                with open(self.current_text_log_path, "a", encoding="utf-8") as f:
                    f.write(line)
            except Exception as e:
                print(f"即時ログファイルへの書き込みエラー: {e}")

    def pause(self):
        """
        録音だけを止める。たまっている音声はキューに送り、文字起こしは裏で続ける。
        resume() で録音に戻るか、stop() で残りを文字起こしして終える。
        """
        if not self.is_running:
            return
        self.is_running = False
        print("\n録音を一時停止中...")

        if self.stream is not None:
            try:
                try:
                    self.stream.stop()
                finally:
                    self.stream.close()
                print("録音ストリームを停止しました。")
            except Exception as e:
                print(f"録音ストリームの停止中にエラーが発生しました: {e}")
            self.stream = None
        self._destroy_aggregate()
        # ストリーム停止後に届いたコールバックは無視する
        self.stop_flag.set()

        # 保存に成功したときだけ last_wav_path / wav_paths にパスを残す
        if self.wav_writer:
            try:
                self.wav_writer.close()
                self.last_wav_path = self.current_wav_path
                self.wav_paths.append(self.current_wav_path)
                print(f"WAVデータを {self.current_wav_path} に保存完了しました。")
            except Exception as e:
                print(f"WAVファイルのクローズ中にエラーが発生しました: {e}")
            self.wav_writer = None
        self.current_wav_path = None

        with self.buffer_lock:
            if self.partial_audio_buffer:
                print(f"残りの音声データ ({sum(data.shape[0] for data in self.partial_audio_buffer)}フレーム) をキューに追加します。")
            self._flush_buffer_locked()

        self.is_paused = True
        self._append_text_log("--- 一時停止 ---\n")

    def resume(self):
        """一時停止から録音に戻る。WAV は新しいファイルになる。失敗したら一時停止のまま例外を出す。"""
        if not self.is_paused:
            return
        self.stop_flag.clear()
        try:
            self._open_input()
        except Exception:
            self.stop_flag.set()
            raise
        self.is_paused = False
        self._append_text_log("--- 再開 ---\n")

    def stop(self):
        """
        録音を止め、残りの音声をすべて文字起こししてから戻る (一時停止中に呼んでもよい)。
        順番: 一時停止 (ストリーム停止・残りの音声をキューへ) → 終了の合図 (None) → ワーカー終了待ち
        """
        if not self.is_running and not self.is_paused:
            print("⚠️ 録音していないので停止処理はスキップします。")
            return
        print("\n録音停止中...")
        self.pause()
        self.is_paused = False

        # モデルが使えないときは、たまった音声を文字起こしせずに捨てる (WAV には残っている)
        self.last_stop_skipped = self.model is None
        if self.last_stop_skipped:
            reason = f"モデル読み込みエラー: {self.model_error}" if self.model_error else "モデル読み込み前に停止"
            print(f"{reason}のため、文字起こしはスキップします。")
            self.skip_transcription.set()

        # 終了の合図は必ず残りの音声より後ろに入れる
        self.audio_queue.put(None)

        if self.thread is not None:
            print("残りの文字起こし処理を待っています...")
            self.thread.join()
            self.thread = None

        if self.current_text_log_path:
            self._append_text_log("\n--- 録音停止 ---\n")
            print(f"即時ログを {self.current_text_log_path} に保存完了しました。")
            self.current_text_log_path = None

        self.update_progress('saving', self.processing_progress['total_items'], self.processing_progress['total_items'])
        print("録音停止処理が完了しました。")

    def save(self, filename):
        with open(filename, "w", encoding="utf-8") as f:
            f.write("\n".join(self.text_results)) 
        print(f"文字起こし結果を {filename} に保存しました。")

    def switch_scene(self, scene_title: str):
        """現在の録音シーンを切り替える"""
        if not scene_title:
            print("⚠️ シーン名が空です。")
            return False

        if scene_title in self.scene_transcriptions:
            print(f"⚠️ シーン名 '{scene_title}' は既に存在します。別の名前を入力してください。")
            return False

        # 切り替え前の音声は前のシーン名を付けてキューに送り、同じワーカーが順番に処理する
        with self.buffer_lock:
            prev_scene = self.current_scene
            self._flush_buffer_locked()
            self.current_scene = scene_title
        with self.transcription_lock:
            self.scene_transcriptions.setdefault(scene_title, [])

        print(f"\n🎬 シーン切り替え: {prev_scene} → {scene_title}")
        return True

    def add_transcription(self, text: str, scene_name: str = None):
        """文字起こし結果をシーンに追加 (および即時ログに追記)。scene_name 省略時は現在のシーン。"""
        if scene_name is None:
            scene_name = self.current_scene

        # 1. GUI用のシーンリストに追加
        with self.transcription_lock:
            if scene_name not in self.scene_transcriptions:
                self.scene_transcriptions[scene_name] = []
            self.scene_transcriptions[scene_name].append(text)

        print(f"シーン '{scene_name}' にテキストを追加: '{text[:50]}...'")
        
        # 2. 即時テキストログへの追記
        if self.current_text_log_path:
            try:
                # "a" (append) モードでファイルを開き、テキストを追記
                with open(self.current_text_log_path, "a", encoding="utf-8") as f:
                    f.write(text + "\n")
            except Exception as e:
                print(f"即時ログファイルへの書き込みエラー: {e}")
    
    def update_progress(self, stage: str, processed: int = None, total: int = None):
        """処理進行状況を更新"""
        self.processing_progress['current_stage'] = stage
        if processed is not None:
            self.processing_progress['processed_items'] = processed
        if total is not None:
            self.processing_progress['total_items'] = total
    
    def get_progress_percentage(self):
        """進行状況のパーセンテージを取得"""
        if self.processing_progress['total_items'] == 0:
            return 0
        return int((self.processing_progress['processed_items'] / self.processing_progress['total_items']) * 100)

    def save_all_scenes(self, output_dir=None):
        """
        全シーンの文字起こしを保存
        - 各シーンの.txtを log/output/ フォルダ内に保存
        """
        if output_dir is None:
            output_dir = os.path.join("log", "output")
        os.makedirs(output_dir, exist_ok=True)
        self.scenes = {}

        with self.transcription_lock:
            scene_data_copy = {scene: list(texts) for scene, texts in self.scene_transcriptions.items()}

        for scene, texts in scene_data_copy.items():
            clean_texts = [t for t in texts if t.strip()]
            if not clean_texts:
                print(f"シーン '{scene}' は空なのでスキップします。")
                continue
            safe_name = scene.replace("/", "_").replace("\\", "_")
            file_path = os.path.join(output_dir, f"{safe_name}.txt")
            with open(file_path, "w", encoding="utf-8") as f:
                f.write("\n".join(clean_texts))
            print(f"💾 保存完了: {file_path}")
            self.scenes[scene] = "\n".join(clean_texts)

    @property
    def transcription(self):
        return "\n".join(self.text_results)
    
    def save_combined_scenario(self, scenario_title, output_dir=None):
        """
        全シーンをまとめて1つのテキストファイルに保存。
        - 結合テキストは log/scenario_log/ フォルダ内に保存
        """
        if not self.scenes:
            print("DEBUG: scenesが空です。save_all_scenes()を先に呼んでください。")
            return None

        if output_dir is None:
            output_dir = os.path.join("log", "scenario_log")
        os.makedirs(output_dir, exist_ok=True)
        safe_title = scenario_title.replace("/", "_").replace("\\", "_")
        combined_file_path = os.path.join(output_dir, f"{safe_title}.txt")

        sentence_terminators = ("。", "！", ".", "!", "?")

        with open(combined_file_path, "w", encoding="utf-8") as f:
            for idx, (scene_name, text) in enumerate(self.scenes.items()):
                f.write(f"【{scene_name}】\n")
                lines = text.splitlines()
                for line in lines:
                    line = line.rstrip()
                    if not line:
                        continue
                    f.write(line)
                    if line.endswith(sentence_terminators):
                        f.write("\n\n")
                    else:
                        f.write("\n")
                f.write("\n\n\n")

        print(f"全シーン結合テキスト保存完了: {combined_file_path}")
        return combined_file_path
