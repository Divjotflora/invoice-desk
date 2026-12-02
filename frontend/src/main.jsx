import React from 'react'
import { createRoot } from 'react-dom/client'
import '@fontsource/public-sans/400'
import '@fontsource/public-sans/500'
import '@fontsource/public-sans/600'
import '@fontsource/public-sans/700'
import '@fontsource/big-shoulders-stencil-display/800'
import './styles.css'
import App from './App.jsx'

createRoot(document.getElementById('root')).render(<App />)
