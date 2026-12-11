var _a;
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import path from 'path';
import monacoEditorPluginModule from 'vite-plugin-monaco-editor';
var monacoEditorPlugin = (_a = monacoEditorPluginModule.default) !== null && _a !== void 0 ? _a : monacoEditorPluginModule;
export default defineConfig({
    plugins: [
        react(),
        monacoEditorPlugin({
            languageWorkers: ['editorWorkerService'],
        }),
    ],
    resolve: {
        alias: {
            '@': path.resolve(__dirname, './src'),
        },
    },
    build: {
        rollupOptions: {
            output: {
                manualChunks: {
                    'monaco-editor': ['monaco-editor'],
                    'lightweight-charts': ['lightweight-charts'],
                    'antd': ['antd', '@ant-design/icons'],
                    'vendor': ['react', 'react-dom', 'react-router-dom'],
                },
            },
        },
        chunkSizeWarningLimit: 1000,
    },
    server: {
        port: 5173,
        strictPort: true,
        host: true,
        // 2026-12-11：登录自启动前端时不再自动打开浏览器（此前 open:true 会拉起 /login）
        open: false,
        proxy: {
            '/api': {
                target: 'http://localhost:8000',
                changeOrigin: true,
            },
        },
    },
});
