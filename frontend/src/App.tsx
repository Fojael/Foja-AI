import React, { useState, useEffect, useCallback } from 'react';
import { useChat } from './hooks/useChat';
import { useMemories } from './hooks/useMemories';
import { useVoiceOutput } from './hooks/useVoiceOutput';
import { Layout } from './components/Layout/Layout';

export const App: React.FC = () => {
  const [currentView, setCurrentView] = useState<'chat' | 'memory'>('chat');

  const {
    conversations,
    activeConversationId,
    activeConversation,
    isLoading,
    isInitialLoading,
    error,
    backendHealthy,
    selectConversation,
    startNewChat,
    deleteConversation,
    sendMessage,
    dismissError,
  } = useChat();

  const memoryState = useMemories();
  const voiceOutput = useVoiceOutput({ initialLanguage: 'en-US' });

  // Stop speech if the currently spoken message disappears (e.g., conversation deleted/reset)
  useEffect(() => {
    if (!voiceOutput.isSpeaking || !voiceOutput.speakingMessageId) return;
    const stillExists = activeConversation?.messages.some(
      (m) => m.id === voiceOutput.speakingMessageId
    );
    if (!stillExists) {
      voiceOutput.stop();
    }
  }, [activeConversation, voiceOutput]);

  const handleSelectConversation = useCallback(
    (id: string) => {
      voiceOutput.stop();
      selectConversation(id);
    },
    [selectConversation, voiceOutput]
  );

  const handleNewChat = useCallback(() => {
    voiceOutput.stop();
    startNewChat();
  }, [startNewChat, voiceOutput]);

  const handleDeleteConversation = useCallback(
    async (id: string) => {
      if (activeConversationId === id) {
        voiceOutput.stop();
      }
      await deleteConversation(id);
    },
    [activeConversationId, deleteConversation, voiceOutput]
  );

  const handleSelectView = useCallback(
    (view: 'chat' | 'memory') => {
      if (view !== 'chat') {
        voiceOutput.stop();
      }
      setCurrentView(view);
    },
    [voiceOutput]
  );

  if (isInitialLoading) {
    return (
      <div className="app-loading-screen">
        <div className="logo-badge-lg pulse">F</div>
        <h2>Initializing Foja AI</h2>
        <p>Connecting to backend and loading conversation history...</p>
      </div>
    );
  }

  return (
    <Layout
      conversations={conversations}
      activeConversationId={activeConversationId}
      activeConversation={activeConversation}
      isLoading={isLoading}
      error={error}
      backendHealthy={backendHealthy}
      currentView={currentView}
      pendingSuggestionsCount={memoryState.stats.suggested}
      memoryState={memoryState}
      voiceOutput={voiceOutput}
      onSelectView={handleSelectView}
      onSelectConversation={handleSelectConversation}
      onNewChat={handleNewChat}
      onDeleteConversation={handleDeleteConversation}
      onSendMessage={sendMessage}
      onDismissError={dismissError}
    />
  );
};

export default App;
