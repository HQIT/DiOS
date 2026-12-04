import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig(({ mode }) => {
  const non1 = mode === 'non1';
  return {
    base: non1 ? '/' : '/dios/',
    plugins: [react(), ...(non1 ? [{name:'non1-entry',transformIndexHtml:{order:'pre' as const,handler(html:string) {
      return html.replace('/src/main.tsx','/src/non1-main.tsx').replace('<title>DiOS</title>','<title>No.N1</title>');
    }}}] : [])],
    build: {outDir:non1?'dist-non1':'dist'},
    server: {proxy: {
      '/api/v1': {target:process.env.NON1_API_URL || 'http://127.0.0.1:13593'},
      '/dios/api/non1': {
        target: process.env.NON1_API_URL || 'http://127.0.0.1:13593',
        rewrite: (path:string) => path.replace(/^\/dios\/api/, '/api'),
      },
      ...(!non1 ? {'/dios/api': {
        target: process.env.VITE_API_URL || 'http://localhost:8000',
        rewrite: (path:string) => path.replace(/^\/dios\/api/, '/api'),
      }} : {}),
    }},
  };
})
