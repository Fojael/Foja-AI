import React from 'react';
import {
  VOICE_LANGUAGE_OPTIONS,
  type UseVoiceOutputReturn,
  type VoiceLanguage,
} from '../../types/voice';

interface HeaderProps {
  title: string;
  onToggleSidebar: () => void;
  onNewChat: () => void;
  isSidebarOpen: boolean;
  voiceOutput?: UseVoiceOutputReturn;
}

export const Header: React.FC<HeaderProps> = ({
  title,
  onToggleSidebar,
  onNewChat,
  isSidebarOpen,
  voiceOutput,
}) => {
  return (
    <header className="chat-header">
      <div className="chat-header-left">
        <button
          type="button"
          className="header-menu-btn"
          onClick={onToggleSidebar}
          aria-label={isSidebarOpen ? 'Close sidebar' : 'Open sidebar'}
        >
          ☰
        </button>
        <h2 className="current-chat-title">{title}</h2>
      </div>

      <div className="chat-header-right">
        {voiceOutput && (
          <div className="tts-header-controls">
            {voiceOutput.isSupported ? (
              <>
                <button
                  type="button"
                  className={`btn-tts-toggle ${voiceOutput.isEnabled ? 'enabled' : ''}`}
                  onClick={() =>
                    voiceOutput.isEnabled
                      ? voiceOutput.disableSpeech()
                      : voiceOutput.enableSpeech()
                  }
                  aria-label={voiceOutput.isEnabled ? 'Disable speech' : 'Enable speech'}
                  aria-pressed={voiceOutput.isEnabled}
                  title={voiceOutput.infoText}
                >
                  <span>{voiceOutput.isEnabled ? '🔊 Speech On' : '🔇 Enable Speech'}</span>
                </button>

                {voiceOutput.isEnabled && (
                  <>
                    <select
                      value={voiceOutput.selectedLanguage}
                      onChange={(e) => voiceOutput.setLanguage(e.target.value as VoiceLanguage)}
                      className="tts-select"
                      aria-label="Speech output language"
                      title="Speech output language"
                    >
                      {VOICE_LANGUAGE_OPTIONS.map((opt) => (
                        <option key={opt.code} value={opt.code}>
                          {opt.code}
                        </option>
                      ))}
                    </select>

                    <select
                      value={voiceOutput.selectedVoice?.voiceURI ?? ''}
                      onChange={(e) => {
                        if (e.target.value) {
                          voiceOutput.selectVoice(e.target.value);
                        }
                      }}
                      disabled={voiceOutput.availableVoices.length === 0}
                      className="tts-select tts-voice-select"
                      aria-label="Speech voice"
                      title="Select installed browser/Windows speech voice"
                    >
                      {voiceOutput.availableVoices.length === 0 ? (
                        <option value="">No voices installed</option>
                      ) : (
                        <>
                          {!voiceOutput.selectedVoice && (
                            <option value="">
                              No {voiceOutput.selectedLanguage} voice
                            </option>
                          )}
                          {voiceOutput.availableVoices.map((v) => (
                            <option key={v.voiceURI} value={v.voiceURI}>
                              {v.name} ({v.lang})
                            </option>
                          ))}
                        </>
                      )}
                    </select>

                    {voiceOutput.isSpeaking && (
                      <button
                        type="button"
                        className="btn-tts-stop"
                        onClick={voiceOutput.stop}
                        aria-label="Stop speech playback"
                      >
                        ⏹ Stop
                      </button>
                    )}
                  </>
                )}
              </>
            ) : (
              <span
                className="tts-unavailable-note"
                role="note"
                aria-label="Text-to-speech unavailable in this browser"
              >
                Speech unavailable
              </span>
            )}
          </div>
        )}

        <div className="model-pill" title="Hardware-optimized local model (Ollama)">
          <span className="model-pill-dot" />
          <span className="model-pill-name">llama3.2:1b</span>
        </div>
        <button
          type="button"
          className="btn-header-new-chat"
          onClick={onNewChat}
          title="Start a new chat"
        >
          + New Chat
        </button>
      </div>
    </header>
  );
};
