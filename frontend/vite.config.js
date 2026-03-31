import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig({
  plugins: [react()],
  base: './',
  // WSL2: NTFS on /mnt/c doesn't support atomic renames.
  // Keep Vite's dep cache on the Linux filesystem.
  cacheDir: '/tmp/vite-governium',
});
