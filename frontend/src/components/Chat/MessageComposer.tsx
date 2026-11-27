import React, { useState, useRef, useEffect, useCallback } from 'react';
import { useVoiceInput } from '../../hooks/useVoiceInput';
import { VOICE_LANGUAGE_OPTIONS, type VoiceLanguage } from '../../types/voice';

export function appendTranscriptToDraft(existingDraft: string, transcript: string): string {
  const cleanTranscript = transcript.trim();
  if (!cleanTranscript) {
    return existingDraft;
  }
  if (!existingDraft) {
    return cleanTranscript;
  }
  return /\s$/.test(existingDraft)
    ? `${existingDraft}${cleanTranscript}`
    : `${existingDraft} ${cleanTranscript}`;
}

interface MessageComposerProps {
  onSend: (message: string) => void;
  isLoading: boolean;
  prefillValue?: string;
}

export const MessageComposer: React.FC<MessageComposerProps> = ({
  onSend,
  isLoading,
  prefillValue = '',
}) => {
  const [content, setContent] = useState(prefillValue);
  const [isConsentPromptOpen, setIsConsentPromptOpen] = useState(false);
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  const handleVoiceFinalTranscript = useCallback((transcript: string) => {
    setContent((prev) => appendTranscriptToDraft(prev, transcript));
    if (textareaRef.current) {
      textareaRef.current.focus();
    }
  }, []);

  const {
    isSupported: isVoiceSupported,
    isRecording,
    hasConsent,
    disclosureText,
    language,
    interimTranscript,
    error: voiceError,
    setLanguage,
    acceptConsent,
    startRecording,
    stopRecording,
    cancelRecording,
    clearError,
    clearTranscript,
  } = useVoiceInput({
    initialLanguage: 'en-US',
    onFinalTranscript: handleVoiceFinalTranscript,
  });

  // Sync prefillValue when passed (e.g. from suggestion pill)
  useEffect(() => {
    if (prefillValue) {
      setContent(prefillValue);
      if (textareaRef.current) {
        textareaRef.current.focus();
      }
    }
  }, [prefillValue]);

  // Auto-resize textarea height as content changes
  useEffect(() => {
    if (textareaRef.current) {
      textareaRef.current.style.height = 'auto';
      const scrollHeight = textareaRef.current.scrollHeight;
      // Cap max height to ~200px
      textareaRef.current.style.height = `${Math.min(scrollHeight, 200)}px`;
    }
  }, [content]);

  const handleSubmit = (e?: React.FormEvent) => {
    if (e) e.preventDefault();
    const trimmed = content.trim();
    if (!trimmed || isLoading || isRecording) return;

    onSend(trimmed);
    setContent('');
    clearTranscript();
    clearError();

    // Reset height
    if (textareaRef.current) {
      textareaRef.current.style.height = 'auto';
      textareaRef.current.focus();
    }
  };

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      handleSubmit();
    }
  };

  const handleMicClick = () => {
    if (isLoading || isRecording || !isVoiceSupported) return;
    clearError();
    if (!hasConsent) {
      setIsConsentPromptOpen(true);
      return;
    }
    startRecording();
  };

  const handleAcceptConsent = () => {
    acceptConsent();
    setIsConsentPromptOpen(false);
    // Do not auto-start recording on consent; user clicks the mic button explicitly.
  };

  const isSendDisabled = !content.trim() || isLoading || isRecording;

  return (
    <div className="composer-container">
      {/* Voice Consent Disclosure Banner */}
      {isVoiceSupported && isConsentPromptOpen && !hasConsent && (
        <div
          className="voice-disclosure-banner"
          role="dialog"
          aria-label="Voice input disclosure"
        >
          <p className="voice-disclosure-text">{disclosureText}</p>
          <div className="voice-disclosure-actions">
            <button
              type="button"
              className="voice-btn voice-btn-accept"
              onClick={handleAcceptConsent}
            >
              I Understand &amp; Enable Mic
            </button>
            <button
              type="button"
              className="voice-btn voice-btn-secondary"
              onClick={() => setIsConsentPromptOpen(false)}
            >
              Not Now
            </button>
          </div>
        </div>
      )}

      {/* Voice Error Banner */}
      {voiceError && (
        <div className="voice-error-banner" role="alert">
          <span>{voiceError}</span>
          <button
            type="button"
            className="voice-error-dismiss"
            onClick={clearError}
            aria-label="Dismiss voice error"
          >
            ✕
          </button>
        </div>
      )}

      {/* Active Recording & Interim Transcript Status */}
      {isRecording && (
        <div className="voice-recording-bar" role="status" aria-live="polite">
          <div className="voice-recording-status">
            <span className="voice-recording-dot" aria-hidden="true" />
            <span className="voice-recording-label">
              Recording ({language}) — speak now
            </span>
          </div>
          {interimTranscript && (
            <div className="voice-interim-preview" aria-label="Interim speech transcript">
              <span className="voice-interim-tag">Listening:</span>{' '}
              <span className="voice-interim-text">{interimTranscript}</span>
            </div>
          )}
        </div>
      )}

      <form onSubmit={handleSubmit} className="composer-form">
        <textarea
          ref={textareaRef}
          value={content}
          onChange={(e) => setContent(e.target.value)}
          onKeyDown={handleKeyDown}
          placeholder={
            isLoading
              ? 'Foja AI is responding...'
              : isRecording
                ? 'Listening for speech... Click Stop when finished.'
                : 'Message Foja AI... (Enter to send, Shift+Enter for newline)'
          }
          disabled={isLoading || isRecording}
          rows={1}
          className="composer-textarea"
          aria-label="Message input"
        />

        <div className="composer-controls">
          {isVoiceSupported ? (
            <>
              <select
                value={language}
                onChange={(e) => setLanguage(e.target.value as VoiceLanguage)}
                disabled={isLoading || isRecording}
                className="voice-lang-select"
                aria-label="Voice input language"
                title="Voice input language"
              >
                {VOICE_LANGUAGE_OPTIONS.map((opt) => (
                  <option key={opt.code} value={opt.code}>
                    {opt.code}
                  </option>
                ))}
              </select>

              {!isRecording ? (
                <button
                  type="button"
                  onClick={handleMicClick}
                  disabled={isLoading}
                  className="composer-mic-btn"
                  aria-label="Start voice input"
                  title={
                    hasConsent
                      ? 'Start voice input'
                      : 'Review voice disclosure and enable microphone'
                  }
                >
                  🎙
                </button>
              ) : (
                <div className="voice-active-actions">
                  <button
                    type="button"
                    onClick={stopRecording}
                    className="voice-btn voice-btn-stop"
                    aria-label="Stop recording and insert text"
                    title="Stop recording and insert text"
                  >
                    Stop
                  </button>
                  <button
                    type="button"
                    onClick={cancelRecording}
                    className="voice-btn voice-btn-cancel"
                    aria-label="Cancel recording and discard"
                    title="Cancel recording and discard"
                  >
                    Cancel
                  </button>
                </div>
              )}
            </>
          ) : (
            <span
              className="voice-unavailable-note"
              role="note"
              aria-label="Voice input unavailable in this browser"
              title="Voice input is not supported in this browser. Use Chrome or Edge, or type your message."
            >
              Mic unavailable
            </span>
          )}

          <button
            type="submit"
            disabled={isSendDisabled}
            className={`composer-send-btn ${isSendDisabled ? 'disabled' : ''}`}
            aria-label="Send message"
            title="Send message"
          >
            {isLoading ? (
              <span className="spinner-icon" aria-hidden="true" />
            ) : (
              <span className="send-icon" aria-hidden="true">▲</span>
            )}
          </button>
        </div>
      </form>
      <div className="composer-hints">
        {isVoiceSupported
          ? 'Foja AI can make mistakes. Verify important information. Voice text is reviewed before sending.'
          : 'Foja AI can make mistakes. Verify important information. Voice input is unsupported in this browser.'}
      </div>
    </div>
  );
};
